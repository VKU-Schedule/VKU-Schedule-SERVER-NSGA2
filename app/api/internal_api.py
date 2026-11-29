"""API nội bộ (không đi qua API Gateway): User Service gọi sau khi admin import thời khoá biểu."""
import logging

from flask import Blueprint, current_app, jsonify, request

from app.config.collections import CLASSES_COLLECTION
from app.service.class_sync import ClassImportError, build_class_docs, replace_collection

internal_bp = Blueprint("internal", __name__)
logger = logging.getLogger(__name__)


def _encoder():
    model = getattr(current_app, "model", None)
    if model is None:
        return None
    return lambda texts: model.encode(texts, batch_size=64, show_progress_bar=False)


@internal_bp.route("/classes/import", methods=["POST"])
def import_classes():
    """
    Thay toàn bộ collection lớp học phần bằng dữ liệu import mới
    ---
    tags:
      - Internal
    consumes:
      - application/json
    parameters:
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [classes]
          properties:
            classes:
              type: array
              description: >
                Các dòng thời khoá biểu. Nhận tên field Mongo (course_name, class_index, language, field,
                class_in_progress, sub_topic, teacher, day, periods, area, room, weeks, class_size),
                tên field entity Schedule của User Service, hoặc tên cột CSV tiếng Việt.
              items:
                type: object
    responses:
      200:
        description: Đã thay collection
        schema:
          type: object
          properties:
            imported: {type: integer}
            collection: {type: string}
      400:
        description: Body sai hoặc danh sách rỗng (collection giữ nguyên)
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or "classes" not in data:
        return jsonify({"error": "Body cần 'classes'"}), 400
    try:
        docs = build_class_docs(data["classes"], _encoder())
    except ClassImportError as exc:
        return jsonify({"error": str(exc)}), 400
    count = replace_collection(current_app.db, CLASSES_COLLECTION, docs)
    logger.info("Đã import %d lớp vào %s", count, CLASSES_COLLECTION)
    return jsonify({"imported": count, "collection": CLASSES_COLLECTION}), 200
