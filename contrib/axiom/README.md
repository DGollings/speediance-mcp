# Axiom dashboards

Dashboards for the events `speediance-mcp sync` sends to Axiom (see "Your data" in the main README).

- `overview.json`: level and XP, blocks, days, tonnes, hours; volume by block and body part; session log
- `trophies.json`: achievements with progress, personal records (estimated 1RM), all time
- `strength.json`: estimated 1RM and working weight per lift, weekly sets per muscle, Speediance's form scores
- `form-lab.json`: ghost / partial / one-sided rep rates, left vs right per lift, effort, bar speed and range of
  motion per rep, fatigue curve, sets that broke down
- `heart-body.json`: heart rate and zones per block, body weight, BMI, steps, dietary intake

Regenerate after editing `build_dashboards.py` (`python contrib/axiom/build_dashboards.py [dataset]`), then
create or replace them through the Axiom API (`POST /v2/dashboards` with `{"dashboard": <file>}`) or the
Axiom MCP. Heart-rate zones use the max HR set at the top of the script.

A Table chart only renders as columns when its query ends in `summarize`; `Dash.table` takes care of that.
