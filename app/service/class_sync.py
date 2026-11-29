"""Đồng bộ lớp học phần từ lần import thời khoá biểu của admin (User Service) vào Mongo.

User Service đọc CSV của data-processor (`/process/classes`), lưu bảng MySQL `schedules`, rồi gửi
các dòng đó tới `POST /internal/classes/import`. Module này chuyển mỗi dòng về đúng dạng document
mà `database/embedding/embedding_data.py` tạo ra, rồi thay toàn bộ collection lớp trong một bước:
ghi vào collection tạm, sau đó `renameCollection(dropTarget=True)`. Nếu lỗi giữa chừng thì
collection cũ không bị đụng tới.

Ánh xạ cột (CSV tiếng Việt → MySQL `schedules` → Mongo), xem docs/class-sync.md.
"""
import math
import threading
import uuid
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

# field Mongo -> các tên field chấp nhận trong request (tên Mongo, tên cột MySQL / entity Java, cột CSV)
FIELD_ALIASES: Dict[str, Sequence[str]] = {
    "course_name": ("course_name", "courseName", "Tên học phần"),
    "class_index": ("class_index", "classNumber", "class_number", "Lớp"),
    "language": ("language", "Ngôn ngữ"),
    "field": ("field", "major", "Chuyên ngành"),
    "class_in_progress": ("class_in_progress", "classGroup", "class_group", "Lớp theo học"),
    "sub_topic": ("sub_topic", "subtopic", "Chủ đề phụ"),
    "teacher": ("teacher", "instructor", "Giảng viên"),
    "day": ("day", "dayOfWeek", "day_of_week", "Thứ"),
    "periods": ("periods", "Tiết"),
    "area": ("area", "location", "Khu vực"),
    "room": ("room", "roomNumber", "room_number", "Số phòng"),
    # Dữ liệu cũ (embedding_data.py) giữ nguyên tên cột tiếng Việt cho tuần học
    "Tuần học": ("weeks", "Tuần học"),
    "class_size": ("class_size", "capacity", "Sỉ số"),
}

_INT_FIELDS = ("class_index", "class_size")

_import_lock = threading.Lock()


class ClassImportError(ValueError):
    """Dữ liệu import không hợp lệ (→ HTTP 400)."""


def _is_missing(value: Any) -> bool:
    return value is None or (isinstance(value, float) and math.isnan(value))


def _text(value: Any) -> Optional[str]:
    if _is_missing(value):
        return None
    text = str(value).strip()
    return text or None


def _int(value: Any) -> Optional[int]:
    text = _text(value)
    if text is None:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return int(number) if number.is_integer() else None


def parse_periods(value: Any) -> List[int]:
    """`[1, 2, 3]`, `"[1, 2, 3]"`, `"1,2,3"`, `"1->3"` -> [1, 2, 3]; trống / hỏng -> []."""
    if _is_missing(value):
        return []
    if isinstance(value, (list, tuple)):
        parts: Iterable[Any] = value
    else:
        parts = str(value).strip().strip("[]").split(",")
    periods = set()
    try:
        for part in parts:
            if isinstance(part, (int, float)) and not isinstance(part, bool):
                if isinstance(part, float) and not part.is_integer():
                    return []
                periods.add(int(part))
                continue
            text = str(part).strip()
            if not text:
                continue
            if "->" in text:
                start, end = (int(x) for x in text.split("->"))
                periods.update(range(start, end + 1))
            else:
                periods.add(int(float(text)))
    except ValueError:
        return []
    return sorted(periods)


def _pick(row: Dict[str, Any], names: Sequence[str]) -> Any:
    for name in names:
        if name in row:
            return row[name]
        bom = "﻿" + name
        if bom in row:
            return row[bom]
    return None


def to_class_doc(row: Dict[str, Any]) -> Dict[str, Any]:
    """Một dòng import -> document lớp (cùng dạng embedding_data.py, chưa có embedding).

    Chuỗi rỗng thành None (dữ liệu cũ là NaN; hàm chuẩn hoá coi hai giá trị như nhau).
    Các giá trị "không xác định" như `Thứ _`, `Chưa xếp phòng`, `Khác`, `-` được giữ nguyên.
    """
    if not isinstance(row, dict):
        raise ClassImportError("Mỗi lớp phải là JSON object")
    doc: Dict[str, Any] = {}
    for field, names in FIELD_ALIASES.items():
        raw = _pick(row, names)
        if field == "periods":
            doc[field] = parse_periods(raw)
        elif field in _INT_FIELDS:
            doc[field] = _int(raw)
        else:
            doc[field] = _text(raw)
    if not doc["course_name"]:
        raise ClassImportError("Lớp thiếu 'course_name'")
    return doc


def embedding_text(doc: Dict[str, Any]) -> str:
    """Như embedding_data.py: "tên - chủ đề phụ" hoặc chỉ tên."""
    if doc.get("sub_topic"):
        return f"{doc['course_name']} - {doc['sub_topic']}"
    return doc["course_name"]


def build_class_docs(rows: Any,
                     encode: Optional[Callable[[List[str]], Sequence[Sequence[float]]]] = None) -> List[Dict[str, Any]]:
    if not isinstance(rows, list):
        raise ClassImportError("'classes' phải là mảng")
    if not rows:
        # Không cho import rỗng xoá sạch collection
        raise ClassImportError("'classes' rỗng: không thay dữ liệu lớp bằng danh sách trống")
    docs = []
    for position, row in enumerate(rows):
        try:
            docs.append(to_class_doc(row))
        except ClassImportError as exc:
            raise ClassImportError(f"Lớp thứ {position + 1}: {exc}") from None
    if encode is not None:
        vectors = encode([embedding_text(doc) for doc in docs])
        for doc, vector in zip(docs, vectors):
            doc["embedding"] = [float(x) for x in vector]
    return docs


def replace_collection(db: Any, name: str, docs: List[Dict[str, Any]]) -> int:
    """Thay toàn bộ `db[name]` bằng `docs` (ghi collection tạm rồi đổi tên)."""
    staging_name = f"{name}__import_{uuid.uuid4().hex[:12]}"
    staging = db[staging_name]
    with _import_lock:
        try:
            staging.insert_many([dict(doc) for doc in docs])
            staging.create_index([("course_name", 1), ("sub_topic", 1)])
            staging.rename(name, dropTarget=True)
        except Exception:
            db.drop_collection(staging_name)
            raise
    return len(docs)
