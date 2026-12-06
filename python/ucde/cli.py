"""Command-line access to the evidence ledger and optional local inference."""

import argparse
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from . import __version__
from .archive import verify_archive
from .crate import create_crate
from .demo import run_demo
from .mcp_server import main as serve_mcp
from .model import ConflictError, Evidence, LedgerHead, ValidationError, bounded_integer, validated_evidence
from .ollama import DEFAULT_TIMEOUT, DEFAULT_URL, OllamaClient, OllamaError
from .packet import PACKET_MAX_BYTES, PACKET_STRATEGIES, compare_packets, export_packet, replay_packet, verify_packet
from .ranking import STRATEGIES
from .store import MAX_REVISION, MemoryStore


MAX_INPUT_BYTES = 1024 * 1024


def _add_search_arguments(parser: argparse.ArgumentParser, *, portable: bool) -> None:
    parser.add_argument("query", help="search text, or an empty string to browse")
    parser.add_argument("--context", action="append", default=[], metavar="KEY=VALUE")
    for selector in ("subject", "variable", "method", "scale"):
        parser.add_argument(f"--{selector}")
    for cutoff, description in (
        ("known-at", "inclusive upper bound on recording time"),
        ("observed-after", "inclusive lower bound on observation time"),
        ("observed-before", "inclusive upper bound on observation time"),
        ("target-at", "observation time to rank towards"),
    ):
        parser.add_argument(f"--{cutoff}", metavar="ISO_8601", help=description,
                            required=portable and cutoff == "known-at")
    strategies = PACKET_STRATEGIES if portable else STRATEGIES
    parser.add_argument("--strategy", choices=sorted(strategies), default="adaptive",
                        help="ranking strategy (nearest requires --target-at)")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--candidate-limit", type=int, default=200)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ucde", description="Local experimental evidence memory", allow_abbrev=False)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--db", type=Path, help="evidence database for ledger commands")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="initialize an evidence database")
    verify = commands.add_parser("verify", help="audit the file and ledger invariants; exit 1 on any problem")
    verify.add_argument("--max-problems", type=int, metavar="N", help="maximum reported ledger problems (default: 100)")
    verify.add_argument("--head-file", type=Path, metavar="TRUSTED_JSON", help="independently stored ledger chain head")
    verify.add_argument("file", nargs="?", type=Path, help="packet file, equivalent to verify-packet")
    verify.add_argument("--expected-sha256", help="independently obtained packet digest")

    enable_chain = commands.add_parser("enable-chain", help="enable schema 3 commitments on a new copy of the ledger")
    enable_chain.add_argument("--output", type=Path, metavar="NEW_DB", required=True, help="new database file")
    commands.add_parser("chain-head", help="show the current schema 3 ledger head")

    checkpoint = commands.add_parser("checkpoint", help="fingerprint the retained ledger history")
    checkpoint.add_argument("--known-at", metavar="ISO_8601", help="inclusive recording cutoff")
    checkpoint.add_argument("--expected-sha256", help="independently stored checkpoint digest, requires --known-at")

    archive = commands.add_parser("archive", help="write retained ledger history to a new archive file")
    archive.add_argument("--output", type=Path, metavar="NEW_PATH", required=True, help="new archive file to write")
    archive.add_argument("--known-at", metavar="ISO_8601", help="inclusive recording cutoff")

    verify_archive_command = commands.add_parser("verify-archive", help="verify a history archive offline")
    verify_archive_command.add_argument("file", type=Path, help="UTF-8 history archive")
    verify_archive_command.add_argument("--expected-sha256", required=True, help="independently stored checkpoint digest")

    crate = commands.add_parser("crate", help="package a verified archive as an RO-Crate")
    crate.add_argument("archive", type=Path, help="UTF-8 history archive")
    crate.add_argument("--expected-sha256", required=True, help="independently stored checkpoint digest")
    crate.add_argument("--output", type=Path, metavar="NEW_DIR", required=True, help="new crate directory")
    crate.add_argument("--name", required=True, help="dataset name")
    crate.add_argument("--description", required=True, help="dataset description")
    crate.add_argument("--date-published", metavar="YYYY-MM-DD", required=True, help="publication date to record")
    crate.add_argument("--license", metavar="URL_OR_TERMS", required=True, help="license supplied for this crate")

    put = commands.add_parser("put", help="write evidence or append a correction")
    put.add_argument("file", help="UTF-8 evidence JSON file, or - for standard input")
    put.add_argument("--expected-revision", type=int, default=0)

    search = commands.add_parser("search", help="retrieve eligible evidence")
    _add_search_arguments(search, portable=False)
    search.add_argument("--vector-scan-limit", type=int, default=5000)
    search.add_argument("--embedding", type=Path, help="JSON file containing an explicit query vector")
    search.add_argument("--embedding-space", help="identifier of the supplied vector's embedding space")

    export = commands.add_parser("export", help="export a historical evidence packet")
    _add_search_arguments(export, portable=True)
    export.add_argument("--output", type=Path, metavar="NEW_PATH", help="write UTF-8 JSON to a new file")

    verify_packet_command = commands.add_parser("verify-packet", help="verify an evidence packet offline")
    verify_packet_command.add_argument("file", type=Path, help="UTF-8 packet JSON file")
    verify_packet_command.add_argument("--expected-sha256", help="independently obtained packet digest")

    compare = commands.add_parser("compare", help="compare two evidence packets offline")
    compare.add_argument("before", type=Path, help="UTF-8 JSON file for the baseline packet")
    compare.add_argument("after", type=Path, help="UTF-8 JSON file for the comparison packet")
    compare.add_argument("--before-sha256", help="independently obtained baseline packet digest")
    compare.add_argument("--after-sha256", help="independently obtained comparison packet digest")

    replay = commands.add_parser("replay", help="rerun an evidence packet against a read-only ledger")
    replay.add_argument("file", type=Path, help="UTF-8 packet JSON file")
    replay.add_argument("--expected-sha256", help="independently obtained packet digest")

    commands.add_parser("history", help="show all revisions for an evidence ID").add_argument("id")
    retract = commands.add_parser("retract", help="append a retraction")
    restore = commands.add_parser("restore", help="restore an earlier revision in a new revision")
    restore.add_argument("id")
    restore.add_argument("revision", type=int)
    retract.add_argument("id")
    for mutation in (retract, restore):
        mutation.add_argument("--expected-revision", type=int, required=True)
        mutation.add_argument("--source", required=True)
        mutation.add_argument("--locator", required=True)

    purge = commands.add_parser("purge", help="remove all revisions for an evidence ID", allow_abbrev=False)
    purge.add_argument("id")
    purge.add_argument("--expected-revision", type=int, required=True)
    purge.add_argument("--yes", action="store_true", required=True, help="confirm permanent ledger deletion")

    commands.add_parser("demo", help="show receipts, replay and purge detection on a synthetic ledger; --db keeps it")
    commands.add_parser("mcp", help="serve the ledger read-only to AI agents over MCP stdio (requires ucde[mcp])")

    models = commands.add_parser("models", help="list models reported by local Ollama")
    generate = commands.add_parser("generate", help="send explicit text to local Ollama")
    generate.add_argument("--model", required=True)
    prompt = generate.add_mutually_exclusive_group(required=True)
    prompt.add_argument("--prompt")
    prompt.add_argument("--stdin", action="store_true", help="read a UTF-8 prompt from standard input")
    for inference in (models, generate):
        inference.add_argument("--url", default=DEFAULT_URL, help="HTTP origin on a numeric loopback address")
        inference.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, metavar="SECONDS")
    return parser


def _read_input(path: str | Path) -> str:
    if path == "-":
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    else:
        with Path(path).open("rb") as source:
            raw = source.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValidationError("input exceeds 1 MiB")
    return raw.decode("utf-8-sig")


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError("JSON contains a duplicate object key")
        result[key] = value
    return result


def _read_json(path: str | Path) -> object:
    def invalid_constant(value: str) -> None:
        raise ValidationError(f"invalid JSON constant {value}")

    return json.loads(_read_input(path), object_pairs_hook=_unique_object, parse_constant=invalid_constant)


def _read_head(path: Path) -> LedgerHead:
    values = _read_json(path)
    if not isinstance(values, dict) or values.keys() != {"format", "ledger_id", "sequence", "sha256"}:
        raise ValidationError("head file must describe a ledger head with format, ledger_id, sequence and sha256")
    return LedgerHead(**values)


@contextmanager
def _new_file(target: Path) -> Iterator[None]:
    """Claim a new database file for the block; if the block fails, remove it and its companions."""
    companions = tuple(target.with_name(target.name + suffix) for suffix in ("-journal", "-wal", "-shm"))
    for path in companions:
        if path.exists() or path.is_symlink():
            raise FileExistsError(f"output has an existing SQLite companion file: {path}")
    reserved = target.open("xb")
    try:
        reserved.close()
        yield
    except BaseException:
        for path in (*companions, target):
            with suppress(OSError):
                path.unlink()
        raise


def _enable_chain(store: MemoryStore, output: Path) -> LedgerHead:
    target = output.absolute()
    with _new_file(target):
        with (
            closing(store._connect()) as source,
            closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True)) as copy,
        ):
            source.backup(copy)
        return MemoryStore(target).enable_chain()


def _demo(args: argparse.Namespace) -> None:
    if args.db is None:
        with TemporaryDirectory(prefix="ucde-demo-") as directory:
            run_demo(sys.stdout, Path(directory) / "ucde-demo.db", kept=False)
    else:
        with _new_file(args.db.absolute()):
            run_demo(sys.stdout, args.db, kept=True)


def _search_options(args: argparse.Namespace) -> dict:
    context = {}
    for item in args.context:
        key, separator, value = item.partition("=")
        if not separator or not key or not value or key in context:
            raise ValidationError("--context requires a distinct KEY=VALUE for each entry")
        context[key] = value
    return {
        "context": context, "subject": args.subject, "variable": args.variable, "method": args.method,
        "scale": args.scale, "known_at": args.known_at, "observed_after": args.observed_after,
        "observed_before": args.observed_before, "target_at": args.target_at,
        "limit": args.limit, "candidate_limit": args.candidate_limit, "strategy": args.strategy,
    }


def _search(store: MemoryStore, args: argparse.Namespace) -> dict:
    options = _search_options(args)
    embedding = None
    if args.embedding is not None:
        vector = _read_json(args.embedding)
        if not isinstance(vector, list):
            raise ValidationError("--embedding must contain a JSON array")
        embedding = vector
    return asdict(store.search(
        args.query, **options, vector_scan_limit=args.vector_scan_limit,
        embedding=embedding, embedding_space=args.embedding_space,
    ))


def _export(store: MemoryStore, args: argparse.Namespace) -> dict | None:
    packet = export_packet(store, args.query, **_search_options(args))
    encoded = (json.dumps(packet, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")
    if len(encoded) > PACKET_MAX_BYTES:
        raise ValidationError("export exceeds the packet verification size limit")
    if args.output is None:
        sys.stdout.buffer.write(encoded)
        return None
    output = args.output.open("xb")
    try:
        with output as destination:
            destination.write(encoded)
    except (OSError, KeyboardInterrupt):
        with suppress(OSError):
            args.output.unlink()
        raise
    return {"path": str(args.output), "sha256": packet["sha256"]}


def _read_packet(path: Path) -> bytes:
    with path.open("rb") as source:
        return source.read(PACKET_MAX_BYTES + 1)


def _verify(args: argparse.Namespace) -> dict:
    packet = verify_packet(_read_packet(args.file), expected_sha256=args.expected_sha256)
    return {"status": "verified", "sha256": packet["sha256"]}


def _compare(args: argparse.Namespace) -> dict:
    return compare_packets(
        _read_packet(args.before), _read_packet(args.after),
        before_sha256=args.before_sha256, after_sha256=args.after_sha256,
    )


def _ledger(args: argparse.Namespace) -> dict | list | None:
    if args.command == "put":
        values = _read_json(args.file)
        if not isinstance(values, dict):
            raise ValidationError("evidence input must be a JSON object")
        try:
            evidence = validated_evidence(Evidence(**values))
        except TypeError as error:
            raise ValidationError(f"invalid evidence fields: {error}") from error
        bounded_integer(args.expected_revision, "expected_revision", 0, MAX_REVISION)
        if args.expected_revision and not args.db.is_file():
            raise ConflictError(f"expected revision {args.expected_revision}, found 0")
    elif args.command in {"retract", "restore", "purge"} and not args.db.is_file():
        raise FileNotFoundError("evidence store does not exist")

    read_only = args.command in {
        "search", "history", "export", "verify", "replay", "checkpoint", "archive", "enable-chain", "chain-head",
    }
    store = MemoryStore(args.db, read_only=read_only)
    match args.command:
        case "init":
            return {"database": str(store.path)}
        case "verify":
            limit = args.max_problems if args.max_problems is not None else 100
            head = _read_head(args.head_file) if args.head_file is not None else None
            return asdict(store.verify(max_problems=limit, expected_head=head))
        case "enable-chain":
            return asdict(_enable_chain(store, args.output))
        case "chain-head":
            return asdict(store.chain_head())
        case "checkpoint":
            return asdict(store.checkpoint(known_at=args.known_at, expected_sha256=args.expected_sha256))
        case "archive":
            return asdict(store.export_archive(args.output, known_at=args.known_at))
        case "put":
            return asdict(store.put(evidence, expected_revision=args.expected_revision))
        case "search":
            return _search(store, args)
        case "export":
            return _export(store, args)
        case "replay":
            return replay_packet(store, _read_packet(args.file), expected_sha256=args.expected_sha256)
        case "history":
            return [asdict(revision) for revision in store.history(args.id)]
        case "retract":
            return asdict(store.retract(args.id, expected_revision=args.expected_revision, source=args.source,
                                        locator=args.locator))
        case "restore":
            return asdict(store.restore(args.id, args.revision, expected_revision=args.expected_revision,
                                        source=args.source, locator=args.locator))
        case "purge":
            return {"purged": store.purge(args.id, expected_revision=args.expected_revision)}
        case _:
            raise AssertionError("unhandled ledger command")


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    inference = args.command in {"models", "generate"}
    packet_verification = args.command == "verify-packet" or (args.command == "verify" and args.file is not None)
    if args.command == "verify":
        if packet_verification and args.head_file is not None:
            parser.error("--head-file applies to the ledger audit")
        if packet_verification and (args.db is not None or args.max_problems is not None):
            parser.error("--db and --max-problems apply to the ledger audit")
        if not packet_verification and args.expected_sha256 is not None:
            parser.error("--expected-sha256 requires a packet file")
    db_optional = inference or packet_verification or args.command in {"compare", "verify-archive", "crate", "demo"}
    if not db_optional and args.db is None:
        parser.error("ledger commands require --db PATH before the subcommand")
    if args.command == "mcp":
        # Standard output belongs to the MCP transport, so this path never prints a payload.
        return serve_mcp([f"--db={args.db}"])

    payload: dict | list | None
    try:
        if inference:
            client = OllamaClient(args.url, timeout=args.timeout)
            if args.command == "models":
                payload = {"models": client.list_models()}
            else:
                prompt = _read_input("-") if args.stdin else args.prompt
                payload = client.generate(args.model, prompt)
        elif packet_verification:
            payload = _verify(args)
        elif args.command == "verify-archive":
            payload = asdict(verify_archive(args.file, expected_sha256=args.expected_sha256))
        elif args.command == "crate":
            payload = asdict(create_crate(
                args.archive, args.output, expected_sha256=args.expected_sha256, name=args.name,
                description=args.description, date_published=args.date_published, license=args.license,
            ))
        elif args.command == "compare":
            payload = _compare(args)
        elif args.command == "demo":
            _demo(args)
            payload = None
        else:
            payload = _ledger(args)
        if payload is not None:
            print(json.dumps(payload, allow_nan=False))
        if args.command == "verify" and not packet_verification and isinstance(payload, dict) and not payload["ok"]:
            return 1
        if args.command in {"replay", "checkpoint", "verify-archive"} and isinstance(payload, dict) and payload["matched"] is False:
            return 1
    except ConflictError as error:
        print(f"ucde: revision conflict: {error}", file=sys.stderr)
        return 1
    except (ValueError, OSError, RecursionError, sqlite3.Error, OllamaError) as error:
        print(f"ucde: {error}", file=sys.stderr)
        return 1
    return 0
