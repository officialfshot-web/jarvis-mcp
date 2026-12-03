Write like a senior engineer.
- Minimal: fewest files and lines that fully do the job.
- No frameworks or build tools unless needed; vanilla HTML/CSS/JS by default.
- No dead code, no placeholder functions, no TODOs, no over-abstraction.
- Clear names; short comments only where intent isn't obvious.
- Handle errors properly.
- Everything must actually work.

## Token-saving rules (Dec 2026)
- Read INDEX.md first; never read a whole file. Open only the needed range: sed -n 'START,ENDp' FILE.
- Use grep -n to locate code; read ~20 lines around the hit.
- Edit with small find-and-replace patches, not full-file rewrites.
- After any edit, run: sudo python3 tools/make_index.py (keeps the index current).
- Tool outputs stay short: summaries and tails only; full output goes to logs/.
