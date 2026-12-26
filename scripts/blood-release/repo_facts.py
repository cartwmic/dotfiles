"""Only the argparse help for the standalone command, including terminal width and color."""
import argparse

p = argparse.ArgumentParser(description='Structural facts about a git repo at a pinned rev.',
            epilog='Put REPO before --scope: --scope takes every following word as a glob.')
p.add_argument('repo')
p.add_argument('--rev', default='HEAD')
p.add_argument('--parts', help='TSV lines: GLOB<TAB>PART NAME, first match wins. '
                               '* stays in one path segment, ** crosses /')
p.add_argument('--scope', nargs='+', action='extend', metavar='GLOB',
               help='files to detail; glob rules as --parts; repeat the flag or list many globs '
                    '(all are kept); REPO must come first')
p.add_argument('--since-days', type=int, default=120)
p.add_argument('--max-commit-files', type=int, default=15)
p.add_argument('--out', help='write JSON here instead of stdout')
p.add_argument('--force', action='store_true', help='let --out replace a file that is already there')
p.add_argument('--summary', action='store_true',
               help='print one line per top-level key instead of the JSON (JSON still goes to --out)')
p.print_help()
