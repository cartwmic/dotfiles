# Precision check (public fixture)

Written from the public assertions in test_vouch_workflow.py for the recorded requirements round. It is not a copy of any recorded report.

Repairs
1. [MATERIAL] Line 13: the owner is not named. Change `shows the owner` to `shows the named owner`
2. [MATERIAL] Line 56: the review needs its reviewer. Change `the date of the last review` to `the date and reviewer of the last review`
3. [MATERIAL] Lines 256 and 261: the lock wait and the journal row are not stated. Change `waits for the lock` to `waits for the lock to release`. Change `writes one row` to `writes one row per step`.
4. [MATERIAL] Line 276: retries need a log line. Change `after three attempts` to `after three attempts and a log line`
5. [MATERIAL] Line 280: skipped cases need a reason. Change `names every skipped case` to `names every skipped case and its reason`
6. [MATERIAL] Line 40: the step needs a reason it exists.
7. [MATERIAL] Line 70: the owner field rule is unclear.
8. [MATERIAL] Line 120: the timeout rule has no source.
