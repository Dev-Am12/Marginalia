# Kill-Point Sweep Results

| # | call id | tool | mode | exit | records | latency ms | staged files kept of baseline | workspace unchanged | recovery identical |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | deadlines-1-ingest-0 | ingest_file | BEFORE | 130 | 4 | 31 | 0/4 | yes | yes |
| 2 | deadlines-1-ingest-0 | ingest_file | DURING | 130 | 6 | 30 | 0/4 | yes | yes |
| 3 | deadlines-1-ingest-0 | ingest_file | AFTER | 130 | 7 | 31 | 0/4 | yes | yes |
| 4 | deadlines-1-ingest-1 | ingest_file | BEFORE | 130 | 7 | 15 | 0/4 | yes | yes |
| 5 | deadlines-1-ingest-1 | ingest_file | DURING | 130 | 9 | 30 | 0/4 | yes | yes |
| 6 | deadlines-1-ingest-1 | ingest_file | AFTER | 130 | 10 | 15 | 0/4 | yes | yes |
| 7 | deadlines-1-read-1 | extract_deadlines | BEFORE | 130 | 10 | 15 | 0/4 | yes | yes |
| 8 | deadlines-1-read-1 | extract_deadlines | DURING | 130 | 12 | 61 | 0/4 | yes | yes |
| 9 | deadlines-1-read-1 | extract_deadlines | AFTER | 130 | 13 | 15 | 0/4 | yes | yes |
| 10 | deadlines-1-ingest-2 | ingest_file | BEFORE | 130 | 13 | 30 | 0/4 | yes | yes |
| 11 | deadlines-1-ingest-2 | ingest_file | DURING | 130 | 15 | 15 | 0/4 | yes | yes |
| 12 | deadlines-1-ingest-2 | ingest_file | AFTER | 130 | 16 | 30 | 0/4 | yes | yes |
| 13 | deadlines-1-ingest-3 | ingest_file | BEFORE | 130 | 16 | 31 | 0/4 | yes | yes |
| 14 | deadlines-1-ingest-3 | ingest_file | DURING | 130 | 18 | 31 | 0/4 | yes | yes |
| 15 | deadlines-1-ingest-3 | ingest_file | AFTER | 130 | 19 | 61 | 0/4 | yes | yes |
| 16 | deadlines-1-read-3 | extract_deadlines | BEFORE | 130 | 19 | 47 | 0/4 | yes | yes |
| 17 | deadlines-1-read-3 | extract_deadlines | DURING | 130 | 21 | 47 | 0/4 | yes | yes |
| 18 | deadlines-1-read-3 | extract_deadlines | AFTER | 130 | 22 | 31 | 0/4 | yes | yes |
| 19 | deadlines-1-stage-ics | stage_ics | BEFORE | 130 | 22 | 15 | 0/4 | yes | yes |
| 20 | deadlines-1-stage-ics | stage_ics | DURING | 130 | 25 | 47 | 1/4 | yes | yes |
| 21 | deadlines-1-stage-ics | stage_ics | AFTER | 130 | 25 | 31 | 1/4 | yes | yes |
| 22 | deadlines-1-stage-json | stage_ics | BEFORE | 130 | 25 | 31 | 1/4 | yes | yes |
| 23 | deadlines-1-stage-json | stage_ics | DURING | 130 | 28 | 31 | 2/4 | yes | yes |
| 24 | deadlines-1-stage-json | stage_ics | AFTER | 130 | 28 | 47 | 2/4 | yes | yes |
| 25 | deadlines-1-stage-report | stage_report | BEFORE | 130 | 28 | 47 | 2/4 | yes | yes |
| 26 | deadlines-1-stage-report | stage_report | DURING | 130 | 31 | 31 | 3/4 | yes | yes |
| 27 | deadlines-1-stage-report | stage_report | AFTER | 130 | 31 | 46 | 3/4 | yes | yes |
| 28 | deadlines-1-stage-review | defer | BEFORE | 130 | 31 | 31 | 3/4 | yes | yes |
| 29 | deadlines-1-stage-review | defer | DURING | 130 | 33 | 47 | 4/4 | yes | yes |
| 30 | deadlines-1-stage-review | defer | AFTER | 130 | 33 | 31 | 4/4 | yes | yes |
| 31 | RUN_END | RUN_END | AT_RUN_END | 130 | 33 | 15 | 4/4 | yes | yes |

clean halts: 31/31
clean recoveries: 31/31
target latency ms: <= 1000 (hard limit < 2000)
rows over the 1000 ms target: 0 of 31
latency ms: p50=31, p95=61, max=61
