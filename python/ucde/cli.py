"""Command-line access to the evidence ledger and optional local inference."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import sys

from . import __version__
from .model import ConflictError, Evidence, ValidationError, bounded_integer, validated_evidence
from .ollama import DEFAULT_TIMEOUT, DEFAULT_URL, OllamaClient, OllamaError
from .ranking import STRATEGIES
from .store import MAX_REVISION, MemoryStore


MAX_INPUT_BYTES = 1024 * 1024


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ucde", description="Local experimental evidence memory", allow_abbrev=False)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--db", type=Path, help="evidence database for ledger commands")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="initialize an evidence database")
    verify = commands.add_parser("verify", help="audit the file and ledger invariants; exit 1 on any problem")
    verify.add_argument("--max-problems", type=int, default=100, metavar="N")

    put = commands.add_parser("put", help="write evidence or append a correction")
    put.add_argument("file", help="UTF-8 evidence JSON file, or - for standard input")
    put.add_argument("--expected-revision", type=int, default=0)

    search = commands.add_parser("search", help="retrieve eligible evidence")
    search.add_argument("query", help="search text, or an empty string to browse")
    search.add_argument("--context", action="append", default=[], metavar="KEY=VALUE")
    for selector in ("subject", "variable", "method", "scale"):
        search.add_argument(f"--{selector}")
    for cutoff in ("known-at", "observed-before", "target-at"):
        search.add_argument(f"--{cutoff}", metavar="ISO_8601")
    search.add_argument("--strategy", choices=sorted(STRATEGIES), default="adaptive")
    search.add_argument("--limit", type=int, default=10)
    search.add_argument("--candidate-limit", type=int, default=200)
    search.add_argument("--vector-scan-limit", type=int, default=5000)
    search.add_argument("--embedding", type=Path, help="JSON file containing an explicit query vector")
    search.add_argument("--embedding-space", help="identifier of the supplied vector's embedding space")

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


def _search(store: MemoryStore, args: argparse.Namespace) -> dict:
    context = {}
    for item in args.context:
        key, separator, value = item.partition("=")
        if not separator or not key or not value or key in context:
            raise ValidationError("--context requires a distinct KEY=VALUE for each entry")
        context[key] = value
    embedding = None
    if args.embedding is not None:
        vector = _read_json(args.embedding)
        if not isinstance(vector, list):
            raise ValidationError("--embedding must contain a JSON array")
        embedding = vector
    return asdict(store.search(
        args.query, context=context, subject=args.subject, variable=args.variable, method=args.method,
        scale=args.scale, known_at=args.known_at, observed_before=args.observed_before, target_at=args.target_at,
        limit=args.limit, candidate_limit=args.candidate_limit, vector_scan_limit=args.vector_scan_limit,
        strategy=args.strategy, embedding=embedding, embedding_space=args.embedding_space,
    ))


def _ledger(args: argparse.Namespace) -> dict | list:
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

    store = MemoryStore(args.db, read_only=args.command in {"search", "history", "verify"})
    match args.command:
        case "init":
            return {"database": str(store.path)}
        case "verify":
            return asdict(store.verify(max_problems=args.max_problems))
        case "put":
            return asdict(store.put(evidence, expected_revision=args.expected_revision))
        case "search":
            return _search(store, args)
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
    if not inference and args.db is None:
        parser.error("ledger commands require --db PATH before the subcommand")

    payload: dict | list
    try:
        if inference:
            client = OllamaClient(args.url, timeout=args.timeout)
            if args.command == "models":
                payload = {"models": client.list_models()}
            else:
                prompt = _read_input("-") if args.stdin else args.prompt
                payload = client.generate(args.model, prompt)
        else:
            payload = _ledger(args)
        print(json.dumps(payload, allow_nan=False))
        if args.command == "verify" and isinstance(payload, dict) and not payload["ok"]:
            return 1
    except ConflictError as error:
        print(f"ucde: revision conflict: {error}", file=sys.stderr)
        return 1
    except (ValueError, OSError, RecursionError, sqlite3.Error, OllamaError) as error:
        print(f"ucde: {error}", file=sys.stderr)
        return 1
    return 0
