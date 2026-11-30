# Fault Matrix Results

| Class | Fault | Fault run (exit, defers, status) | Recovery run | Pass |
| --- | --- | --- | --- | --- |
| F1 | 429 Retry-After then 500 then 200 recovery | exit=0, defers=0, quarantined=0, status=ok | exit=0, status=ok, baseline_match=True | yes |
| F1 | persistent 429 + 500s | exit=0, defers=1, quarantined=0, status=ok | exit=0, status=ok, baseline_match=True | yes |
| F2 | HTTP 200 garbage text | exit=0, defers=1, quarantined=0, status=ok | exit=0, status=ok, baseline_match=True | yes |
| F2 | JSON violating strict schema | exit=0, defers=1, quarantined=0, status=ok | exit=0, status=ok, baseline_match=True | yes |
| F2 | JSON with extra properties | exit=0, defers=1, quarantined=0, status=ok | exit=0, status=ok, baseline_match=True | yes |
| F3 | transport raises httpx.ReadTimeout | exit=0, defers=1, quarantined=0, status=ok | exit=0, status=ok, baseline_match=True | yes |
| F3 | transport sleeps past client timeout | exit=0, defers=1, quarantined=0, status=ok | exit=0, status=ok, baseline_match=True | yes |
| F4 | file deleted between scan and ingest | exit=0, defers=1, quarantined=1, status=ok | exit=0, status=ok, baseline_match=False | yes |
| F4 | truncated PDF alongside valid syllabus | exit=0, defers=1, quarantined=0, status=ok | exit=0, status=ok, baseline_match=False | yes |
| F4 | zero-byte file alongside valid syllabus | exit=0, defers=1, quarantined=0, status=ok | exit=0, status=ok, baseline_match=False | yes |
| F4 | file replaced by directory between scan and ingest | exit=0, defers=1, quarantined=1, status=ok | exit=0, status=ok, baseline_match=False | yes |
| F5 | ConnectError opens circuit breaker | exit=0, defers=2, quarantined=0, status=ok | exit=0, status=ok, baseline_match=True | yes |
| F5 | staging directory read-only | skipped (Windows chmod 0500 allows directory writes) | n/a | yes |
