# Guidance evaluation

- Split: test
- Bootstrap: 1000 resamples, seed 0
- Final run: git_sha=f43303f67d31ce3cf9f40e31379b63e7ecc98fdd, prompt_version=prompt-v4, regex_version=regex-v4, timestamp=2026-12-28T14:55:39Z

## Summary

| source | documents | predicted items | gold items | matched | precision (95% CI) | recall (95% CI) | F1 (95% CI) | guidance-presence agreement (95% CI) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| llm | 112 | 387 | 367 | 321 | 0.829 (0.764-0.896) | 0.875 (0.814-0.934) | 0.851 (0.798-0.900) | 0.973 (0.938-1.000) |
| regex | 112 | 262 | 367 | 129 | 0.492 (0.389-0.605) | 0.351 (0.269-0.440) | 0.410 (0.333-0.484) | 0.821 (0.750-0.893) |

## Per-field exact match over matched pairs

| field | llm | regex |
|---|---:|---:|
| metric | 1.000 | 1.000 |
| metric_text | 0.670 | 0.566 |
| basis | 0.735 | 0.791 |
| period_type | 1.000 | 1.000 |
| fiscal_year | 1.000 | 1.000 |
| fiscal_quarter | 1.000 | 1.000 |
| low | 0.919 | 0.643 |
| high | 0.922 | 0.674 |
| qualifier | 0.981 | 0.791 |
| unit | 0.981 | 0.938 |
| currency | 0.981 | 0.938 |
| evidence | 0.555 | 0.419 |

## Error kinds

| error kind | llm | regex |
|---|---:|---:|
| missed_item | 39 | 212 |
| spurious_item | 59 | 107 |
| wrong_period | 7 | 26 |
| wrong_scale | 0 | 4 |
| wrong_basis | 85 | 27 |
