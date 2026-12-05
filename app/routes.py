# -*- coding: utf-8 -*-
"""网页路由：底册更正上传、版本浏览、抽卷核验。"""

from __future__ import annotations

from flask import (Blueprint, current_app, flash, redirect, render_template,
                   request, url_for)

from . import db, sampling

bp = Blueprint("main", __name__)

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MiB


def _conn():
    return db.get_db(current_app.config["DB_PATH"])


def _read_upload(field_name: str) -> tuple[bytes, str]:
    """读取上传文件，返回 (原始字节, 文件名)。"""
    upload = request.files.get(field_name)
    if upload is None or upload.filename == "":
        raise ValueError("请选择要上传的 CSV 文件")
    raw = upload.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ValueError("上传文件超过 10 MiB 上限")
    return raw, upload.filename


@bp.route("/")
def index():
    with _conn() as conn:
        versions = [db.version_view(conn, v) for v in db.list_versions(conn)]
        backfill_pending = db.pending_backfill_count(conn)
        verifications = db.list_verifications(conn)
    return render_template("index.html",
                           versions=versions,
                           backfill_pending=backfill_pending,
                           verifications=verifications)


@bp.route("/upload", methods=["POST"])
def upload_registry():
    """上传卷号 CSV 更正整册：校验通过才生成新版本，失败不影响旧版。"""
    try:
        raw, filename = _read_upload("registry_file")
        volumes = sampling.parse_volume_csv(raw)
        if not volumes:
            raise ValueError("CSV 中没有解析到任何卷号，请检查文件内容")
        duplicates = sampling.find_duplicates(volumes)
        if duplicates:
            shown = "、".join(duplicates[:20])
            more = " ……" if len(duplicates) > 20 else ""
            raise ValueError(f"底册存在重号 {len(duplicates)} 个，已拒绝更正：{shown}{more}")
        with _conn() as conn:
            digest = db.content_hash(volumes)
            # 逐行卷号及顺序一致才算相同；未补算的旧版也会实时算指纹参与比对。
            same_id = db.most_recent_same_content(conn, digest)
            version_id = db.insert_version(conn, volumes, filename)
        if same_id is not None:
            flash(f"已保存为第 {version_id} 版；内容与第 {same_id} 版完全相同"
                  f"（逐行卷号及顺序一致）。", "info")
        else:
            flash(f"底册更正成功，已保存为第 {version_id} 版（共 {len(volumes)} 个卷号）。",
                  "success")
    except UnicodeDecodeError:
        flash("文件不是有效的 UTF-8 编码 CSV，请另存为 UTF-8 后再上传。", "error")
    except ValueError as exc:
        flash(str(exc), "error")
    except Exception as exc:  # 入库失败等：旧版保持可用
        current_app.logger.exception("registry upload failed")
        flash(f"更正失败，未生成新版本（旧版底册仍可核验）：{exc}", "error")
    return redirect(url_for("main.index"))


@bp.route("/versions/<int:version_id>")
def version_detail(version_id: int):
    with _conn() as conn:
        version = db.get_version(conn, version_id)
        if version is None:
            flash(f"第 {version_id} 版不存在", "error")
            return redirect(url_for("main.index"))
        volumes = db.get_volumes(conn, version_id)
        # 已补算的旧版直接读取保存的指纹；未补算的实时计算（结果一致）。
        fingerprint = version["content_sha256_v2"] or db.content_hash(volumes)
        hash_pending = version["content_sha256_v2"] is None
    return render_template("version_detail.html",
                           version=version, volumes=volumes,
                           fingerprint=fingerprint, hash_pending=hash_pending)


@bp.route("/verify", methods=["GET", "POST"])
def verify():
    with _conn() as conn:
        versions = db.list_versions(conn)

    if request.method == "GET":
        return render_template("verify.html", versions=versions)

    # ---- 表单参数校验 --------------------------------------------------
    try:
        version_id = int(request.form.get("version_id", "").strip())
    except (TypeError, ValueError):
        flash("请选择有效的底册版号", "error")
        return render_template("verify.html", versions=versions), 400

    try:
        seed = int(request.form.get("seed", "").strip())
    except (TypeError, ValueError):
        flash("种子必须是整数（允许负数）", "error")
        return render_template("verify.html", versions=versions), 400

    try:
        quota_raw = request.form.get("quota", "").strip()
        quota = int(quota_raw)
        if quota <= 0:
            raise ValueError
    except (TypeError, ValueError):
        flash("名额必须是正整数", "error")
        return render_template("verify.html", versions=versions), 400

    try:
        raw, filename = _read_upload("sample_file")
    except ValueError as exc:
        flash(str(exc), "error")
        return render_template("verify.html", versions=versions), 400

    try:
        uploaded = sampling.parse_volume_csv(raw)
    except UnicodeDecodeError:
        flash("文件不是有效的 UTF-8 编码 CSV，请另存为 UTF-8 后再上传。", "error")
        return render_template("verify.html", versions=versions), 400

    if not uploaded:
        flash("上传清单中没有解析到任何卷号", "error")
        return render_template("verify.html", versions=versions), 400

    # ---- 核验开始：只使用此刻已生效的各版底册（快照语义） --------------
    with _conn() as conn:
        effective_ids = db.effective_version_ids(conn)
        if version_id not in effective_ids:
            flash(f"第 {version_id} 版底册不存在或尚未生效，无法核验", "error")
            return render_template("verify.html", versions=versions), 400

        selected_volumes = db.get_volumes(conn, version_id)
        result = sampling.verify(selected_volumes, uploaded, seed, quota,
                                 version_id=version_id)

        # 指定版对不上时，列出所有能按原顺序抽出这份清单的其他旧版。
        matching: list[dict] = []
        if not result.passed:
            candidates = [
                (vid, db.get_volumes(conn, vid))
                for vid in effective_ids
                if vid != version_id
            ]
            matching = sampling.find_matching_versions(
                candidates, uploaded, seed, quota
            )

        verification_id = db.insert_verification(
            conn,
            selected_version_id=version_id,
            seed=seed,
            quota=quota,
            filename=filename,
            uploaded_count=len(uploaded),
            passed=result.passed,
            duplicates=result.duplicates,
            missing=result.missing,
            extra=result.extra,
            order_ok=result.order_ok,
            matching_versions=matching,
            result_dict=result.to_dict(),
        )

    return render_template("result.html",
                           r=result,
                           matching=matching,
                           filename=filename,
                           verification_id=verification_id)
