"""Đồng bộ lớp từ lần import của admin: app/service/class_sync.py + POST /internal/classes/import."""
import pytest
from flask import Flask

from app.api.internal_api import internal_bp
from app.api.v2.schedule_api import schedule_v2_bp
from app.config.collections import CLASSES_COLLECTION
from app.service.class_sync import (
    ClassImportError,
    build_class_docs,
    parse_periods,
    replace_collection,
    to_class_doc,
)


class FakeCollection:
    def __init__(self, db, name):
        self.db, self.name, self.docs, self.indexes = db, name, [], []

    def insert_many(self, docs):
        if self.db.fail_insert:
            raise RuntimeError("mất kết nối")
        self.docs.extend(docs)

    def create_index(self, keys):
        self.indexes.append(keys)

    def rename(self, new_name, dropTarget=False):
        if new_name in self.db.collections and not dropTarget:
            raise RuntimeError("target exists")
        del self.db.collections[self.name]
        self.name = new_name
        self.db.collections[new_name] = self

    def find(self, criteria, projection=None):
        excluded = {key for key, value in (projection or {}).items() if not value}
        for doc in self.docs:
            if all(doc.get(key) == value for key, value in criteria.items()):
                yield {key: value for key, value in doc.items() if key not in excluded}


class FakeDb:
    def __init__(self):
        self.collections = {}
        self.fail_insert = False

    def __getitem__(self, name):
        if name not in self.collections:
            self.collections[name] = FakeCollection(self, name)
        return self.collections[name]

    def drop_collection(self, name):
        self.collections.pop(name, None)


# Hai dòng như User Service gửi (tên field entity Schedule, periods là chuỗi lưu trong MySQL)
JAVA_ROW = {
    "courseName": "Lập trình Java", "classNumber": 2, "language": "Tiếng Việt", "major": "",
    "classGroup": "GBA, BA", "subtopic": "", "instructor": "ThS.Nguyễn Văn A", "dayOfWeek": "Thứ Ba",
    "periods": "[1, 2, 3]", "location": "K", "roomNumber": "A107", "weeks": "4->18", "capacity": 60,
}
UNSCHEDULED_ROW = {
    "courseName": "Đề án 2", "classNumber": None, "language": "Tiếng Việt", "major": "BA",
    "classGroup": "", "subtopic": "1 tín chỉ", "instructor": "ThS.Trần Thị B", "dayOfWeek": "Thứ _",
    "periods": "[]", "location": "Khác", "roomNumber": "_", "weeks": "10->15", "capacity": None,
}


@pytest.mark.parametrize("raw, expected", [
    ([1, 2, 3], [1, 2, 3]),
    ("[1, 2, 3]", [1, 2, 3]),
    ("[]", []),
    ("", []),
    (None, []),
    (float("nan"), []),
    ("1->3,5", [1, 2, 3, 5]),
    ("3, 1, 1", [1, 3]),
    ("abc", []),
    ([1.0, 2.0], [1, 2]),
])
def test_parse_periods(raw, expected):
    assert parse_periods(raw) == expected


def test_to_class_doc_maps_entity_fields_to_mongo_shape():
    assert to_class_doc(JAVA_ROW) == {
        "course_name": "Lập trình Java", "class_index": 2, "language": "Tiếng Việt", "field": None,
        "class_in_progress": "GBA, BA", "sub_topic": None, "teacher": "ThS.Nguyễn Văn A", "day": "Thứ Ba",
        "periods": [1, 2, 3], "area": "K", "room": "A107", "Tuần học": "4->18", "class_size": 60,
    }


def test_to_class_doc_keeps_unknown_markers():
    doc = to_class_doc(UNSCHEDULED_ROW)
    assert doc["day"] == "Thứ _" and doc["periods"] == [] and doc["area"] == "Khác" and doc["room"] == "_"
    assert doc["class_index"] is None and doc["class_size"] is None and doc["sub_topic"] == "1 tín chỉ"


def test_to_class_doc_accepts_csv_headers_with_bom():
    doc = to_class_doc({"﻿Tên học phần": "Triết học", "Lớp": "3", "Thứ": "Thứ Hai", "Tiết": "[6, 7]",
                        "Sỉ số": "70.0"})
    assert (doc["course_name"], doc["class_index"], doc["day"], doc["periods"], doc["class_size"]) == \
        ("Triết học", 3, "Thứ Hai", [6, 7], 70)


@pytest.mark.parametrize("rows", [[], None, "x"])
def test_build_rejects_empty_or_non_list(rows):
    with pytest.raises(ClassImportError):
        build_class_docs(rows)


def test_build_rejects_row_without_course_name():
    with pytest.raises(ClassImportError, match="Lớp thứ 2"):
        build_class_docs([JAVA_ROW, {"courseName": "  "}])


def test_build_adds_embedding_like_embedding_data():
    texts = []

    def encode(batch):
        texts.extend(batch)
        return [[0.5, 1] for _ in batch]

    docs = build_class_docs([JAVA_ROW, UNSCHEDULED_ROW], encode)
    assert texts == ["Lập trình Java", "Đề án 2 - 1 tín chỉ"]
    assert docs[0]["embedding"] == [0.5, 1.0]


def test_replace_collection_swaps_whole_collection():
    db = FakeDb()
    db["classes"].docs = [{"course_name": "cũ"}]
    assert replace_collection(db, "classes", build_class_docs([JAVA_ROW])) == 1
    assert [d["course_name"] for d in db["classes"].docs] == ["Lập trình Java"]
    assert list(db.collections) == ["classes"]          # không còn collection tạm
    assert db["classes"].indexes


def test_replace_collection_keeps_old_data_on_failure():
    db = FakeDb()
    db["classes"].docs = [{"course_name": "cũ"}]
    db.fail_insert = True
    with pytest.raises(RuntimeError):
        replace_collection(db, "classes", build_class_docs([JAVA_ROW]))
    assert [d["course_name"] for d in db["classes"].docs] == ["cũ"]
    assert list(db.collections) == ["classes"]


@pytest.fixture
def app():
    app = Flask(__name__)
    app.db = FakeDb()
    app.db[CLASSES_COLLECTION].docs = [{"course_name": "Môn cũ", "class_index": 1.0, "day": "Thứ Hai",
                                        "periods": [1, 2]}]
    app.register_blueprint(internal_bp, url_prefix="/internal")
    app.register_blueprint(schedule_v2_bp, url_prefix="/api/v2")
    return app


def test_import_endpoint_then_schedule_uses_new_classes(app):
    client = app.test_client()
    second = dict(JAVA_ROW, classNumber=3, dayOfWeek="Thứ Tư", periods="[6, 7]")
    response = client.post("/internal/classes/import", json={"classes": [JAVA_ROW, second, UNSCHEDULED_ROW]})
    assert response.status_code == 200
    assert response.get_json() == {"imported": 3, "collection": CLASSES_COLLECTION}

    body = client.post("/api/v2/schedule", json={
        "courses": [{"name": "Lập trình Java"}],
        "preferences": {"version": "2.0", "constraints": [{"prefer": {"day": "thứ 4"}}]},
    }).get_json()
    best = body["schedules"][0]["classes"][0]
    assert (best["class_index"], best["day"], best["periods"]) == ("3", "Thứ Tư", [6, 7])

    old = client.post("/api/v2/schedule", json={
        "courses": [{"name": "Môn cũ"}], "preferences": {"version": "2.0", "constraints": []}}).get_json()
    assert old["schedules"] == [] and old["warnings"]


@pytest.mark.parametrize("body", [{}, {"classes": []}, {"classes": [{"teacher": "x"}]}])
def test_import_endpoint_rejects_bad_body_and_keeps_data(app, body):
    response = app.test_client().post("/internal/classes/import", json=body)
    assert response.status_code == 400
    assert [d["course_name"] for d in app.db[CLASSES_COLLECTION].docs] == ["Môn cũ"]
