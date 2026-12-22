"""A home and settings folders for a test that writes, moves or breaks files, all inside one scratch folder."""
import os
import pwd


def folders(work):
    """{variable: path} of every home and settings folder that chezmoi, git and the commands here read, all inside `work`. Refuses a `work` that is, or leads into, the
    real home: a test with one of these unset or wrong could write to the owner's own files."""
    home, real = os.path.join(work, "home"), os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)
    env = {"HOME": home, "XDG_CONFIG_HOME": home + "/.config", "XDG_STATE_HOME": home + "/.local/state", "XDG_DATA_HOME": home + "/.local/share", "XDG_CACHE_HOME": home + "/.cache",
           "GIT_CONFIG_GLOBAL": os.path.join(work, "gitconfig")}
    for name, path in env.items():
        if os.path.join(os.path.realpath(path), "").startswith(os.path.join(real, "")):
            raise RuntimeError("%s would be in the real home, so nothing was done" % name)
    return env
