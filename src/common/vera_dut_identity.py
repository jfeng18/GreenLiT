"""Resolve the effective DUT identity for disruptive Vera tests."""

import os
import re
import stat
from os import open as open_file
from pathlib import Path

DEFAULT_DMI_SERIAL_PATH = Path("/sys/class/dmi/id/product_serial")
DEFAULT_OPERATOR_ID_PATH = Path("/etc/greenlit/vera-dut-id")
OPERATOR_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def validate_operator_identity_path(path):
    current = Path(path)
    while True:
        metadata = current.lstat()
        if metadata.st_uid != 0:
            raise ValueError(f"Operator DUT ID path is not root-owned: {current}")
        if stat.S_ISLNK(metadata.st_mode):
            raise ValueError(f"Operator DUT ID path contains a symlink: {current}")
        if metadata.st_mode & 0o022:
            raise ValueError(f"Operator DUT ID path is group/world-writable: {current}")
        if current.parent == current:
            break
        current = current.parent


def read_operator_identity(path):
    descriptor = open_file(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"Operator DUT ID is not a regular file: {path}")
        return stream.read()


def resolve_dut_identity(dmi_path=DEFAULT_DMI_SERIAL_PATH,
                         operator_id_path=DEFAULT_OPERATOR_ID_PATH,
                         enforce_operator_ownership=True):
    dmi_path = Path(dmi_path)
    operator_id_path = Path(operator_id_path)
    try:
        serial = dmi_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError as err:
        raise ValueError(
            "DMI product_serial is absent; refusing to fall back because sysfs may be unavailable"
        ) from err
    except OSError as err:
        raise ValueError(f"Cannot read DMI product_serial: {err}") from err
    if serial:
        return serial, "dmi_product_serial", serial

    if enforce_operator_ownership and operator_id_path.parent.is_dir():
        validate_operator_identity_path(operator_id_path.parent)
    try:
        metadata = operator_id_path.lstat()
    except FileNotFoundError:
        return "", "missing", serial
    except OSError as err:
        raise ValueError(f"Cannot validate operator DUT ID: {err}") from err
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"Operator DUT ID is not a regular file: {operator_id_path}")
    if enforce_operator_ownership:
        validate_operator_identity_path(operator_id_path)
    try:
        dut_id = read_operator_identity(operator_id_path)
    except OSError as err:
        raise ValueError(f"Cannot read operator DUT ID: {err}") from err
    if dut_id.endswith("\n"):
        dut_id = dut_id[:-1]
    if dut_id.endswith("\r"):
        dut_id = dut_id[:-1]
    if not OPERATOR_ID_PATTERN.fullmatch(dut_id):
        raise ValueError(
            "Operator DUT ID must be 1..128 characters of letters, digits, '.', "
            "'_' or '-', starting with a letter or digit"
        )
    return dut_id, "operator_file", serial
