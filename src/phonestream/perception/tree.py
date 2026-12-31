import re
import subprocess
import xml.etree.ElementTree as ET


class UiTreeReader:
    def __init__(self, adb, a11y=None):
        self.adb = adb
        self.a11y = a11y

    def _nodes(self, timeout):
        try:
            raw = self.adb.run("exec-out", "uiautomator", "dump", "/dev/tty", timeout=timeout)
            xml = raw[raw.index(b"<hierarchy") : raw.index(b"</hierarchy>") + 12]
            tree = ET.fromstring(xml)
        except (subprocess.TimeoutExpired, RuntimeError, OSError, ValueError, ET.ParseError):
            return []
        return tree.iter("node")

    def _a11y_nodes(self):
        if self.a11y is None:
            return None
        dump = self.a11y.dump()
        if not isinstance(dump, dict) or not dump.get("nodes"):
            return None
        return dump["nodes"]

    def read(self, timeout=6):
        fast = self._a11y_nodes()
        if fast is not None:
            items = []
            for node in fast:
                if node.get("pwd"):
                    continue
                text = (node.get("text") or node.get("desc") or "").strip()
                bounds = node.get("bounds")
                if text and isinstance(bounds, list) and len(bounds) == 4:
                    items.append({"text": text, "bounds": bounds, "id": node.get("id", "")})
            if items:
                return items
        items = []
        for node in self._nodes(timeout):
            text = node.get("text") or node.get("content-desc")
            bounds = list(map(int, re.findall(r"-?\d+", node.get("bounds", ""))))
            if text and len(bounds) == 4 and node.get("password") != "true":
                items.append({"text": text, "bounds": bounds, "id": node.get("resource-id", "")})
        return items

    @staticmethod
    def _resolve_switches(rows, switches, boxes):
        # MIUI nests an unlabeled switch_widget inside the row Switch; real
        # switches never geometrically contain one another, so drop containers.
        containers = {
            j
            for i, a in enumerate(boxes)
            for j, b in enumerate(boxes)
            if i != j and a[0] <= b[0] and a[1] <= b[1] and b[2] <= a[2] and b[3] <= a[3]
        }
        matches = [
            checked
            for i, (left, top, bottom, named, checked) in enumerate(switches)
            if i not in containers and (named or any(x <= left and top <= y < bottom for x, y in rows))
        ]
        return matches[0] if len(matches) == 1 else None

    def switch_state(self, package, labels, timeout=3.5):
        """Match an Android switch to its own label or a label on the same row."""
        fast = self._a11y_nodes()
        if fast is not None:
            rows = []
            switches = []
            boxes = []
            for node in fast:
                if node.get("pkg") != package or node.get("pwd"):
                    continue
                bounds = node.get("bounds")
                if not isinstance(bounds, list) or len(bounds) != 4:
                    continue
                left, top, right, bottom = bounds
                if left >= right or top >= bottom:
                    continue
                named = (node.get("text") or node.get("desc")) in labels
                if named:
                    rows.append((right, (top + bottom) // 2))
                if (
                    node.get("cls", "").endswith("Switch")
                    and node.get("check") is True
                    and node.get("enabled", True) is True
                ):
                    switches.append((left, top, bottom, named, bool(node.get("checked"))))
                    boxes.append((left, top, right, bottom))
            if switches or rows:
                return self._resolve_switches(rows, switches, boxes)
        rows = []
        switches = []
        boxes = []
        for node in self._nodes(timeout):
            if node.get("package") != package or node.get("password") == "true":
                continue
            bounds = list(map(int, re.findall(r"-?\d+", node.get("bounds", ""))))
            if len(bounds) != 4:
                continue
            left, top, right, bottom = bounds
            if left >= right or top >= bottom:
                continue
            named = (node.get("text") or node.get("content-desc")) in labels
            if named:
                rows.append((right, (top + bottom) // 2))
            if (
                node.get("class", "").endswith("Switch")
                and node.get("checkable") == "true"
                and node.get("enabled") == "true"
                and node.get("checked") in {"true", "false"}
            ):
                switches.append((left, top, bottom, named, node.get("checked") == "true"))
                boxes.append((left, top, right, bottom))
        return self._resolve_switches(rows, switches, boxes)
