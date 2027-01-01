import os
import stat
import sys


def chown_data_tree(data_dir, uid, gid):
    device = os.stat(data_dir).st_dev
    for root, directories, files in os.walk(data_dir, topdown=True, followlinks=False):
        for name in directories[:]:
            path = os.path.join(root, name)
            info = os.stat(path, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode) or info.st_dev != device:
                directories.remove(name)
                continue
            os.chown(path, uid, gid)
        for name in files:
            path = os.path.join(root, name)
            info = os.stat(path, follow_symlinks=False)
            if not stat.S_ISLNK(info.st_mode) and info.st_dev == device:
                os.chown(path, uid, gid)
        os.chown(root, uid, gid)


def prepare_data_dir(data_dir, uid, gid):
    os.makedirs(data_dir, mode=0o700, exist_ok=True)
    if os.path.islink(data_dir):
        raise ValueError("DATA_DIR cannot be a symbolic link.")
    if os.geteuid() != 0:
        if os.geteuid() != uid or os.getegid() != gid:
            raise PermissionError("The container user does not match SHOEBOX_UID/SHOEBOX_GID.")
        if not os.access(data_dir, os.W_OK | os.X_OK):
            raise PermissionError("DATA_DIR is not writable by the container user.")
        return None

    marker = os.path.join(data_dir, ".shoebox-owner")
    if os.path.islink(marker):
        raise ValueError("The Shoebox data ownership marker cannot be a symbolic link.")
    if os.path.lexists(marker) and not os.path.isfile(marker):
        raise ValueError("The Shoebox data ownership marker must be a regular file.")
    initialized = False
    try:
        with open(marker, "r", encoding="ascii") as marker_file:
            initialized = marker_file.read() == f"{uid}:{gid}\n"
        marker_stat = os.stat(marker, follow_symlinks=False)
        data_stat = os.stat(data_dir, follow_symlinks=False)
        initialized = initialized and marker_stat.st_uid == uid and marker_stat.st_gid == gid
        initialized = initialized and data_stat.st_uid == uid and data_stat.st_gid == gid
    except FileNotFoundError:
        pass

    if not initialized:
        chown_data_tree(data_dir, uid, gid)
        with open(marker, "w", encoding="ascii") as marker_file:
            marker_file.write(f"{uid}:{gid}\n")
        os.chown(marker, uid, gid)
    return marker if os.path.exists(marker) else None


def main():
    if len(sys.argv) < 2:
        raise ValueError("No container command was provided.")
    data_dir = os.path.abspath(os.environ.get("DATA_DIR", "/data"))
    if os.geteuid() == 0 and (data_dir != "/data" or os.path.realpath(data_dir) != "/data"):
        raise ValueError("Privileged startup only permits DATA_DIR=/data.")

    uid = int(os.environ.get("SHOEBOX_UID", os.geteuid() if os.geteuid() else 10001))
    gid = int(os.environ.get("SHOEBOX_GID", os.getegid() if os.geteuid() else 10001))
    if uid < 1 or gid < 1:
        raise ValueError("Shoebox must run as a non-root UID and GID.")
    is_root = os.geteuid() == 0
    marker = prepare_data_dir(data_dir, uid, gid)
    if is_root:
        os.setgroups([])
        os.setgid(gid)
        os.setuid(uid)
        os.chmod(data_dir, 0o700)
        if marker:
            os.chmod(marker, 0o600)
    os.execvp(sys.argv[1], sys.argv[1:])


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        print(f"Shoebox startup failed: {error}", file=sys.stderr, flush=True)
        raise SystemExit(1) from error
