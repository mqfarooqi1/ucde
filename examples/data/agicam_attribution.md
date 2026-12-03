# AGIcam excerpt attribution

Sangjan, Worasit, Nisit Pukrongta, Trevor Buchanan, Arron Carter, Michael Pumphrey, and Sindhuja Sankaran. *AGIcam Dataset, In-Field IoT Sensor Data for Wheat Phenotyping and Yield Prediction*. Zenodo. DOI `10.5281/zenodo.17970104`. The authors released the dataset under Creative Commons Attribution 4.0 International. [Published dataset and licence](https://zenodo.org/records/17970104), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

Each excerpt retains three selected records and their original CSV field values. The added `source_line` column identifies the line in the published CSV, with the header counted as line 1.

| Excerpt | Published CSV | Original lines | Publisher MD5 for the full file |
|---|---|---|---|
| `agicam_spring_excerpt.csv` | [Spring_wheat_data.csv](https://zenodo.org/records/17970104/files/Spring_wheat_data.csv?download=1) | 4, 5, 1125 | `268d9b633b40e41ac3d1847e14fcd802` |
| `agicam_winter_excerpt.csv` | [Winter_wheat_data.csv](https://zenodo.org/records/17970104/files/Winter_wheat_data.csv?download=1) | 14, 15, 1491 | `ea1ccb9fe9042c45e6791520246e04d4` |

The example records the excerpt file's digest as `local_excerpt_sha256`. With an original CSV, it compares the publisher's MD5 to the original bytes and stores the calculated SHA-256 in `source_sha256`.
