---
name: blood-local
description: Use alongside the blood skill when porting or debugging a dotfiles command in blood/, its launcher or its Python fallback.
---

# Blood commands in dotfiles

- Start with `blood/workspace.blood`. Add the command as a member with its own `package.blood`. Follow `design-matrix` for the dependency on `../common` and its capabilities. The compiler pin lives in `scripts/ci-tool-pins.txt`. After changing package inputs, run `python3 scripts/blood.py stamps > dot_local/share/blood/expected.txt` and commit the result. This lets the live audit check the file without executing source code.
- Keep the public name in `dot_local/bin/executable_<command>`. Follow the existing launcher through `blood-exec <command> python3 -I <fallback> -- "$@"`. Use the Python fallback during conversion. Retire it after the compiled version is verified on every target and existing callers have moved. For the work Mac, name the first program in its approval request. Use only checksum-verified downloads through normal updates. Stop and report a refusal without bypassing it.
- Check Blood’s standard library, bundled packages and `blood/common` for existing helpers before adding your own. Record each input after a successful read. Set the operation and path before a fallible step so a failure names the right file.
- Compare stdout byte for byte, including help and its final newline. Check exit status and documented options. Verify the native action log too. A phone notice test passed while it was calling Python twice.
- For SQLite, test a read-only database with a live writer and uncheckpointed rows. The bundled reader failed that case. Follow `decision-measures` for system SQLite and run the same fixture before switching a command.
