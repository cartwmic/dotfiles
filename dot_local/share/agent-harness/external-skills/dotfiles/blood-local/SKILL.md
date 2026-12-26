---
name: blood-local
description: Use alongside the blood skill when porting or debugging a dotfiles command in blood/, its launcher or its Python fallback.
---

# Blood commands in dotfiles

- Start with `blood/workspace.blood`. Add the command as a member with its own `package.blood`. Follow `decision-measures` for the dependency on `../common` and its capabilities. The compiler pin lives in `scripts/ci-tool-pins.txt`.
- Keep the public name in `dot_local/bin/executable_<command>`. Follow the existing launcher through `blood-exec <command> python3 -I <fallback> -- "$@"`. Keep the Python file available when the binary is missing.
- Look in `blood/common` before writing another option parser, date converter, path helper, subprocess wrapper or JSON-lines encoder. Record each input after a successful read. Set the operation and path before a fallible step so a failure names the right file.
- Compare stdout byte for byte, including help and its final newline. Check exit status and documented options. Verify the native action log too. A phone notice test passed while it was calling Python twice.
- For SQLite, test a read-only database with a live writer and uncheckpointed rows. The bundled reader failed that case. Check the shared system SQLite reader with the same fixture before switching a command.
