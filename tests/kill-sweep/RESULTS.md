# Kill-Point Sweep Results

| # | call id | tool | mode | exit | records | latency ms | staged files kept of baseline | workspace unchanged | recovery identical |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | deadlines-1-ingest-0 | ingest_file | BEFORE | 130 | 4 | 31 | 0/4 | yes | yes |
| 2 | deadlines-1-ingest-0 | ingest_file | DURING | 130 | 6 | 31 | 0/4 | yes | yes |
| 3 | deadlines-1-ingest-0 | ingest_file | AFTER | 130 | 7 | 30 | 0/4 | yes | yes |
| 4 | deadlines-1-ingest-1 | ingest_file | BEFORE | 130 | 7 | 47 | 0/4 | yes | yes |
| 5 | deadlines-1-ingest-1 | ingest_file | DURING | 130 | 9 | 46 | 0/4 | yes | yes |
| 6 | deadlines-1-ingest-1 | ingest_file | AFTER | 130 | 10 | 62 | 0/4 | yes | yes |
| 7 | deadlines-1-read-1 | extract_deadlines | BEFORE | 130 | 10 | 31 | 0/4 | yes | yes |
| 8 | deadlines-1-read-1 | extract_deadlines | DURING | 130 | 12 | 63 | 0/4 | yes | yes |
| 9 | deadlines-1-read-1 | extract_deadlines | AFTER | 130 | 13 | 47 | 0/4 | yes | yes |
| 10 | deadlines-1-ingest-2 | ingest_file | BEFORE | 130 | 13 | 77 | 0/4 | yes | yes |
| 11 | deadlines-1-ingest-2 | ingest_file | DURING | 130 | 15 | 61 | 0/4 | yes | yes |
| 12 | deadlines-1-ingest-2 | ingest_file | AFTER | 130 | 16 | 15 | 0/4 | yes | yes |
| 13 | deadlines-1-ingest-3 | ingest_file | BEFORE | 130 | 16 | 31 | 0/4 | yes | yes |
| 14 | deadlines-1-ingest-3 | ingest_file | DURING | 130 | 18 | 47 | 0/4 | yes | yes |
| 15 | deadlines-1-ingest-3 | ingest_file | AFTER | 130 | 19 | 47 | 0/4 | yes | yes |
| 16 | deadlines-1-read-3 | extract_deadlines | BEFORE | 130 | 19 | 30 | 0/4 | yes | yes |
| 17 | deadlines-1-read-3 | extract_deadlines | DURING | 130 | 21 | 47 | 0/4 | yes | yes |
| 18 | deadlines-1-read-3 | extract_deadlines | AFTER | 130 | 22 | 30 | 0/4 | yes | yes |
| 19 | deadlines-1-stage-ics | stage_ics | BEFORE | 130 | 22 | 16 | 0/4 | yes | yes |
| 20 | deadlines-1-stage-ics | stage_ics | DURING | 130 | 25 | 47 | 1/4 | yes | yes |
| 21 | deadlines-1-stage-ics | stage_ics | AFTER | 130 | 25 | 62 | 1/4 | yes | yes |
| 22 | deadlines-1-stage-json | stage_ics | BEFORE | 130 | 25 | 30 | 1/4 | yes | yes |
| 23 | deadlines-1-stage-json | stage_ics | DURING | 130 | 28 | 62 | 2/4 | yes | yes |
| 24 | deadlines-1-stage-json | stage_ics | AFTER | 130 | 28 | 46 | 2/4 | yes | yes |
| 25 | deadlines-1-stage-report | stage_report | BEFORE | 130 | 28 | 47 | 2/4 | yes | yes |
| 26 | deadlines-1-stage-report | stage_report | DURING | 130 | 31 | 109 | 3/4 | yes | yes |
| 27 | deadlines-1-stage-report | stage_report | AFTER | 130 | 31 | 62 | 3/4 | yes | yes |
| 28 | deadlines-1-stage-review | defer | BEFORE | 130 | 31 | 47 | 3/4 | yes | yes |
| 29 | deadlines-1-stage-review | defer | DURING | 130 | 33 | 61 | 4/4 | yes | yes |
| 30 | deadlines-1-stage-review | defer | AFTER | 130 | 33 | 31 | 4/4 | yes | yes |
| 31 | RUN_END | RUN_END | AT_RUN_END | 130 | 33 | 47 | 4/4 | yes | yes |

clean halts: 31/31
clean recoveries: 31/31
latency ms: p50=47, p95=77, max=109
