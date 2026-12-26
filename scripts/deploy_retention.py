"""Post-deploy rotation. Invoked under deploy.sh's lock with verified image IDs."""

import re
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

from storage_maintenance import Docker, MaintenanceError, REVISION_RE, current_revision

BACKUP = re.compile(r"20[0-9]{6}T[0-9]{6}Z-[a-f0-9]{7}")


def backup_revision(path):
    """Recognize stopped copies made by deploy.sh, never a directory by date alone."""
    if not BACKUP.fullmatch(path.name) or path.is_symlink() or not path.is_dir():
        return None
    try:
        datetime.strptime(path.name[:16], "%Y%m%dT%H%M%SZ")
    except ValueError:
        return None
    data = path / "runtime-server"
    if data.is_symlink() or not data.is_dir():
        return None
    for name in (".complete", "env.before", "previous-revision", "accounts-before"):
        item = path / name
        if item.is_symlink() or not item.is_file():
            return None
    revision = path / "previous-revision"
    if revision.stat().st_size > 64:
        return None
    value = revision.read_text().strip()
    if not REVISION_RE.fullmatch(value) or not any(data.iterdir()):
        return None
    try:
        saved = current_revision(path / "env.before")
    except MaintenanceError:
        return None
    return value if saved == value else None


def backup_plan(latest, target, previous):
    root = latest.parent
    if (
        root.resolve() != root.absolute()
        or not latest.name.endswith("-" + target[:7])
        or backup_revision(latest) != previous
        or not shutil.rmtree.avoids_symlink_attacks
    ):
        raise MaintenanceError("backup_identity_unknown")
    copies = sorted(
        (path for path in root.iterdir() if backup_revision(path) is not None), reverse=True
    )
    if not copies or copies[0] != latest:
        raise MaintenanceError("backup_order_unknown")
    return copies


def image_plan(docker, current, previous):
    if current_revision(Path(".env")) != current[0]:
        raise MaintenanceError("revision_changed")
    images, used = docker.inventory()
    tags = {tag: image["id"] for image in images for tag in image["tags"]}
    if (
        current[1] not in used
        or current[1] == previous[1]
        or any(tags.get("pm-nautilus:" + rev) != key for rev, key in (current, previous))
    ):
        raise MaintenanceError("protected_image_changed")
    protected = used | {current[1], previous[1]}
    if any(
        item["id"] not in {current[1], previous[1]}
        and (item["id"] in used or len(item["tags"]) != 1)
        for item in images
    ):
        print("    已跳过其他容器引用或有多个标签的镜像。")
    return {
        image["id"]: image["tags"][0]
        for image in images
        if image["id"] not in protected and len(image["tags"]) == 1
    }


def rotate(latest, current, previous, docker):
    copies = backup_plan(latest, current[0], previous[0])
    obsolete = image_plan(docker, current, previous)
    for key, tag in obsolete.items():
        if image_plan(docker, current, previous).get(key) != tag:
            raise MaintenanceError("image_inventory_changed")
        # Remove the inspected ID, not a mutable tag. Never force or follow parent layers.
        docker.command("image", "rm", "--no-prune", key)
        print("    已清理旧项目镜像", tag)
    if obsolete and image_plan(docker, current, previous):
        raise MaintenanceError("stale_images_remain")
    for path in copies[2:]:
        if path not in backup_plan(latest, current[0], previous[0])[2:]:
            raise MaintenanceError("backup_inventory_changed")
        shutil.rmtree(path)
        print("    已清理旧部署备份", path.name)
    print(
        f"    完整部署备份 {min(2, len(copies))} 份，保留镜像 {current[0][:7]} 和 {previous[0][:7]}"
    )


def main(backup, target, target_id, previous, previous_id):
    docker_path = shutil.which("docker")
    if not docker_path:
        raise MaintenanceError("docker_unavailable")
    docker = Docker(time.monotonic() + 90, executable=docker_path)
    rotate(Path(backup), (target, target_id), (previous, previous_id), docker)
    from deploy_cache import clean_cache

    clean_cache()


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (OSError, ValueError, MaintenanceError) as exc:
        print(
            "    自动清理中止",
            str(exc) if isinstance(exc, MaintenanceError) else type(exc).__name__,
        )
        sys.exit(1)
