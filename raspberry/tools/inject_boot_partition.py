#!/usr/bin/env python3
"""Inject first-boot files into the FAT boot partition of a Pi OS image.

This small writer uses the FAT32 layout used by Raspberry Pi OS. It only
creates/replaces files in the boot partition and never touches the Linux root
partition. It is intentionally limited to the generated bundle, so a build
cannot accidentally write outside the selected image.
"""

from __future__ import annotations

import json
import math
import os
import struct
import sys
from pathlib import Path


def u16(data: bytes, offset: int) -> int:
    return struct.unpack_from("<H", data, offset)[0]


def u32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


class Fat32:
    def __init__(self, path: Path, partition_offset: int):
        self.path = path
        self.partition_offset = partition_offset
        self.file = path.open("r+b")
        self.file.seek(partition_offset)
        boot = self.file.read(512)
        if boot[510:512] != b"\x55\xaa":
            raise ValueError("assinatura FAT inválida")
        self.bytes_per_sector = u16(boot, 11)
        self.sectors_per_cluster = boot[13]
        self.reserved_sectors = u16(boot, 14)
        self.fat_count = boot[16]
        self.sectors_per_fat = u32(boot, 36)
        self.root_cluster = u32(boot, 44)
        self.fat_offset = partition_offset + self.reserved_sectors * self.bytes_per_sector
        self.data_offset = self.fat_offset + self.fat_count * self.sectors_per_fat * self.bytes_per_sector
        self.cluster_bytes = self.sectors_per_cluster * self.bytes_per_sector
        self.next_free = self._find_free_cluster()

    def close(self) -> None:
        self.file.flush()
        os.fsync(self.file.fileno())
        self.file.close()

    def _fat_entry(self, cluster: int) -> int:
        self.file.seek(self.fat_offset + cluster * 4)
        return struct.unpack("<I", self.file.read(4))[0] & 0x0FFFFFFF

    def _set_fat_entry(self, cluster: int, value: int) -> None:
        for copy in range(self.fat_count):
            offset = self.partition_offset + (self.reserved_sectors + copy * self.sectors_per_fat) * self.bytes_per_sector + cluster * 4
            self.file.seek(offset)
            self.file.write(struct.pack("<I", value))

    def _find_free_cluster(self) -> int:
        cluster = 2
        while self._fat_entry(cluster) != 0:
            cluster += 1
        return cluster

    def _cluster_offset(self, cluster: int) -> int:
        return self.data_offset + (cluster - 2) * self.cluster_bytes

    def _read_cluster(self, cluster: int) -> bytes:
        self.file.seek(self._cluster_offset(cluster))
        return self.file.read(self.cluster_bytes)

    def _write_chain(self, data: bytes) -> int:
        count = max(1, math.ceil(len(data) / self.cluster_bytes))
        clusters: list[int] = []
        candidate = self.next_free
        while len(clusters) < count:
            while self._fat_entry(candidate) != 0:
                candidate += 1
            clusters.append(candidate)
            candidate += 1
        self.next_free = candidate
        for index, cluster in enumerate(clusters):
            next_cluster = clusters[index + 1] if index + 1 < len(clusters) else 0x0FFFFFFF
            self._set_fat_entry(cluster, next_cluster)
            chunk = data[index * self.cluster_bytes : (index + 1) * self.cluster_bytes]
            self.file.seek(self._cluster_offset(cluster))
            self.file.write(chunk.ljust(self.cluster_bytes, b"\0"))
        return clusters[0]

    @staticmethod
    def _short_name(name: str) -> bytes:
        if not name.isascii() or name in {".", ".."}:
            raise ValueError(f"nome FAT não suportado: {name}")
        if "." in name:
            stem, suffix = name.rsplit(".", 1)
            stem, suffix = stem[:8], suffix[:3]
            return (stem.upper().ljust(8) + suffix.upper().ljust(3)).encode("ascii")
        return name.upper()[:11].ljust(11).encode("ascii")

    def _find_entry(self, directory_cluster: int, short_name: bytes) -> tuple[int, bytes] | None:
        cluster = directory_cluster
        while cluster < 0x0FFFFFF8:
            content = self._read_cluster(cluster)
            for offset in range(0, self.cluster_bytes, 32):
                entry = content[offset : offset + 32]
                first = entry[0]
                if first == 0:
                    return None
                if first == 0xE5 or entry[11] == 0x0F:
                    continue
                if entry[:11] == short_name:
                    return self._cluster_offset(cluster) + offset, entry
            cluster = self._fat_entry(cluster)
        return None

    def _find_long_entry(self, directory_cluster: int, long_name: str) -> tuple[int, bytes] | None:
        """Find a directory entry by its long FAT filename.

        Raspberry Pi OS ships cloud-init files whose names are longer than
        the 8.3 short aliases stored in the directory.  Replacing only the
        short alias would create a second file instead of updating
        ``network-config``/``user-data``.  The LFN entries are read here so
        the writer can safely replace files already present in the image.
        """
        cluster = directory_cluster
        long_parts: list[tuple[int, str]] = []
        while cluster < 0x0FFFFFF8:
            content = self._read_cluster(cluster)
            for offset in range(0, self.cluster_bytes, 32):
                entry = content[offset : offset + 32]
                first = entry[0]
                if first == 0:
                    return None
                if first == 0xE5:
                    long_parts.clear()
                    continue
                if entry[11] == 0x0F:
                    order = entry[0]
                    chars = bytearray()
                    for start, length in ((1, 10), (14, 12), (28, 4)):
                        chars.extend(entry[start : start + length])
                    decoded = chars.decode("utf-16le", errors="ignore")
                    decoded = decoded.split("\x00", 1)[0].replace("\uffff", "")
                    long_parts.append((order & 0x1F, decoded))
                    continue
                if long_parts:
                    name = "".join(part for _, part in sorted(long_parts))
                    long_parts.clear()
                    if name == long_name:
                        return self._cluster_offset(cluster) + offset, entry
                if first == 0:
                    return None
            cluster = self._fat_entry(cluster)
        return None

    def _add_entry(self, directory_cluster: int, short_name: bytes, first_cluster: int, size: int) -> None:
        cluster = directory_cluster
        while True:
            content = self._read_cluster(cluster)
            for offset in range(0, self.cluster_bytes, 32):
                entry = content[offset : offset + 32]
                if entry[0] in {0, 0xE5}:
                    value = bytearray(32)
                    value[:11] = short_name
                    value[11] = 0x20
                    struct.pack_into("<H", value, 20, (first_cluster >> 16) & 0xFFFF)
                    struct.pack_into("<H", value, 26, first_cluster & 0xFFFF)
                    struct.pack_into("<I", value, 28, size)
                    self.file.seek(self._cluster_offset(cluster) + offset)
                    self.file.write(value)
                    return
            next_cluster = self._fat_entry(cluster)
            if next_cluster >= 0x0FFFFFF8:
                new_cluster = self.next_free
                while self._fat_entry(new_cluster) != 0:
                    new_cluster += 1
                self.next_free = new_cluster + 1
                self._set_fat_entry(cluster, new_cluster)
                self._set_fat_entry(new_cluster, 0x0FFFFFFF)
                self.file.seek(self._cluster_offset(new_cluster))
                self.file.write(b"\0" * self.cluster_bytes)
                cluster = new_cluster
            else:
                cluster = next_cluster

    def _mkdir(self, directory_cluster: int, name: str) -> int:
        short = self._short_name(name)
        found = self._find_entry(directory_cluster, short)
        if found:
            entry = found[1]
            return (u16(entry, 20) << 16) | u16(entry, 26)
        cluster = self._write_chain(b"\0" * self.cluster_bytes)
        self._add_entry(directory_cluster, short, cluster, 0)
        return cluster

    def write_file(self, relative: str, data: bytes) -> None:
        parts = [item for item in relative.replace("\\", "/").split("/") if item]
        if not parts:
            raise ValueError("caminho vazio")
        directory = self.root_cluster
        for part in parts[:-1]:
            directory = self._mkdir(directory, part)
        short = self._short_name(parts[-1])
        first_cluster = self._write_chain(data)
        found = self._find_entry(directory, short) or self._find_long_entry(directory, parts[-1])
        if found:
            position, _ = found
            self.file.seek(position + 20)
            self.file.write(struct.pack("<H", (first_cluster >> 16) & 0xFFFF))
            self.file.seek(position + 26)
            self.file.write(struct.pack("<H", first_cluster & 0xFFFF))
            self.file.seek(position + 28)
            self.file.write(struct.pack("<I", len(data)))
        else:
            self._add_entry(directory, short, first_cluster, len(data))


def find_boot_partition(image: Path) -> int:
    with image.open("rb") as file:
        file.seek(446)
        for _index in range(4):
            entry = file.read(16)
            partition_type = entry[4]
            start = struct.unpack_from("<I", entry, 8)[0]
            if partition_type in {0x0B, 0x0C, 0x06} and start:
                return start * 512
    raise ValueError("partição FAT boot não encontrada")


def main() -> int:
    if len(sys.argv) == 5:
        # Backwards-compatible form used by v0.2.9.
        image, firstrun, archive, report = map(Path, sys.argv[1:])
        files = [
            {"path": "firstrun.sh", "source": str(firstrun)},
            {"path": "tecnohea.tgz", "source": str(archive)},
        ]
    elif len(sys.argv) == 4:
        image, files_json, report = map(Path, sys.argv[1:])
        files = json.loads(files_json.read_text(encoding="utf-8"))["files"]
    else:
        raise SystemExit(
            "uso: inject_boot_partition.py IMAGE FILES_JSON REPORT "
            "(ou IMAGE FIRSTRUN ARCHIVE REPORT)"
        )
    result: dict[str, object] = {"success": False}
    try:
        offset = find_boot_partition(image)
        fat = Fat32(image, offset)
        try:
            for item in files:
                path = str(item["path"])
                source = Path(str(item["source"]))
                fat.write_file(path, source.read_bytes())
        finally:
            fat.close()
        result.update({"success": True, "boot_partition_offset": offset, "files": [str(item["path"]) for item in files]})
    except Exception as exc:
        result.update({"success": False, "error": str(exc)})
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return 0 if result["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
