"""Interpret saved fingerprint evidence without claiming a verified model identity."""

import math
import re


def reference_members(entry):
    """Expand only explicit reference labels, including GPT's numeric slash shorthand."""
    model = str(entry.get("model") or "").strip().lower()
    label = str(entry.get("display_name") or model).strip().lower()
    parts = [part.strip() for part in label.split("/") if part.strip()]
    prefix = re.match(r"^(.*?)(?=\d)", parts[0]) if parts else None
    members = {model} if model else set()
    for part in parts:
        if part[0].isdigit() and prefix:
            part = prefix.group(1) + part
        members.add(part)
    return members


def _model_assessment(job, analysis=None):
    """Return a transparent closed-reference mismatch score; unavailable evidence stays unscored."""
    job = job or {}
    analysis = analysis if isinstance(analysis, dict) else job.get("analysis") or {}
    supplied_probability = analysis.get("probability")
    if type(supplied_probability) not in {int, float} or not math.isfinite(supplied_probability) or not 0 <= supplied_probability <= 1:
        supplied_probability = None
    result = {"code": "untested", "label": "本轮未测指纹", "tone": "muted", "score": None,
              "reason": "没有本轮数字指纹，鹈鹕表现不作为模型身份评分。",
              "prediction_name": analysis.get("prediction_name") or analysis.get("prediction"),
              "probability": supplied_probability, "job_id": job.get("id"),
              "checked_at": job.get("finished_at") or job.get("started_at") or job.get("created_at"),
              "status": job.get("status")}
    if not job:
        return result
    status = job.get("status")
    if status in {"queued", "running"}:
        return {**result, "code": "running", "label": "检测中", "tone": "info",
                "reason": job.get("progress") or "等待完整三样本结果。"}
    if status != "completed":
        return {**result, "code": "error", "label": "检测失败" if status == "failed" else "检测未完成",
                "tone": "warning", "reason": job.get("error") or job.get("progress") or "本轮未取得完整有效指纹。"}
    result.update(code="review", label="待复核", tone="warning")
    if analysis.get("decision") != "scored" or type(analysis.get("used_outputs")) is not int or analysis["used_outputs"] != 3:
        return {**result, "reason": "缺少三样本有效评分依据，不计算参考分。"}
    ranking = analysis.get("results") or analysis.get("ranking")
    if not isinstance(ranking, list) or not ranking:
        return {**result, "reason": "缺少完整参考排名，不计算参考分。"}
    probabilities = [entry.get("probability") if isinstance(entry, dict) else None for entry in ranking]
    if any(type(value) not in {int, float} or not math.isfinite(value) or not 0 <= value <= 1 for value in probabilities):
        return {**result, "reason": "参考匹配权重无效，不计算参考分。"}
    total = sum(probabilities)
    if not math.isclose(total, 1.0, abs_tol=0.001):
        return {**result, "reason": "参考匹配权重不完整，不计算参考分。"}
    members = [reference_members(entry) for entry in ranking]
    if any(not names for names in members):
        return {**result, "reason": "参考标签不完整，不计算参考分。"}
    expected = str(job.get("model") or "").strip().lower()
    matching = [index for index, names in enumerate(members) if expected and expected in names]
    if not matching:
        return {**result, "reason": "请求模型未在本次参考排名中找到精确标签，别名或未收录模型不硬评分。"}
    top_index = max(range(len(ranking)), key=lambda index: probabilities[index])
    top = ranking[top_index]
    # The display name can be a merged reference class even when its machine ID is singular.
    result.update(prediction_name=top.get("display_name") or top.get("model"), probability=probabilities[top_index])
    if expected in members[top_index] and len(members[top_index]) > 1:
        return {**result, "code": "grouped", "label": "无法区分", "reason": "首选是包含请求模型的合并参考标签，无法区分组内模型，不计算参考分。"}
    # Sum disjoint classes instead of presenting one candidate's weight as an identity probability.
    outside = max(0.0, min(1.0, sum(value for index, value in enumerate(probabilities) if index not in matching)))
    score = outside * 100
    # Keep score and band on the same one-decimal scale shown in the UI.
    score = round(score, 1)
    result["score"] = score
    if round(probabilities[top_index] * 100, 1) < 90:
        return {**result, "reason": "首选匹配权重不足90%，候选不够集中，待复核；分数仍仅表示参考库内模型不符权重。"}
    if score >= 90:
        return {**result, "code": "mismatch", "label": "疑似不符", "tone": "danger",
                "reason": "参考库内至少90%的匹配权重落在请求模型参考类之外；仅提示路由不符，不证明模型能力或价格。"}
    if score <= 10 and expected in members[top_index] and len(members[top_index]) == 1:
        return {**result, "code": "match", "label": "支持预期", "tone": "success",
                "reason": "首选精确匹配请求模型，参考类之外的匹配权重不超过10%；仍不是模型身份认证。"}
    return {**result, "reason": "模型不符参考分处于中间区间，需结合后续独立轮次复核。"}


def _sample_signal(job):
    """Score only explicit complete replies; a retry of the same numeric question is required for 90."""
    evidence = []
    numeric_attempts = {}
    seen = set()
    for index, attempt in enumerate((job or {}).get("attempts") or []):
        validation = attempt.get("validation")
        if (attempt.get("status") != "completed" or attempt.get("response_status") not in {None, "completed"}
                or attempt.get("partial_reply") or attempt.get("truncated")
                or attempt.get("finish_reason") in {"length", "max_tokens"}
                or not isinstance(validation, dict) or validation.get("valid") is not False):
            continue
        sample = attempt.get("sample")
        number = attempt.get("attempt")
        key = (sample, number) if type(sample) is int and type(number) is int else ("unknown", index)
        if key in seen:
            continue
        seen.add(key)
        errors = validation.get("errors") or []
        item = {"sample": sample, "attempt": number, "expected_count": validation.get("expected_count"),
                "parsed_count": validation.get("count"), "out_of_range_count": validation.get("out_of_range_count"),
                "lower": validation.get("lower"), "upper": validation.get("upper"),
                "minimum": validation.get("minimum"), "maximum": validation.get("maximum"), "errors": errors}
        evidence.append(item)
        # Refusals and explanatory text can also contain numbers: their ambiguous format is not a 90-point numeric failure.
        if (type(sample) is int and sample > 0 and type(number) is int and number > 0 and errors
                and set(errors).issubset({"count_mismatch", "out_of_range"})):
            numeric_attempts.setdefault(sample, set()).add(number)
    if not evidence:
        return {"adherence_score": None, "sample_anomaly_count": 0, "sample_evidence": [], "reason": ""}
    repeated = any(len(attempts) >= 2 for attempts in numeric_attempts.values())
    prefix = "同一题两次完整回复均未满足数字数量或范围要求，记90分强异常。" if repeated else "出现完整回复不满足数字要求，记60分样本不稳定。"
    return {"adherence_score": 90.0 if repeated else 60.0, "sample_anomaly_count": len(evidence),
            "sample_evidence": evidence, "reason": prefix + "逐次证据见样本数量与范围；未识别具体路由模型。"}


def assess_fingerprint(job, analysis=None):
    """Combine reference mismatch and completed numeric adherence evidence using the larger rule score."""
    result = _model_assessment(job, analysis)
    signal = _sample_signal(job)
    result.update(model_mismatch_score=result["score"], adherence_score=signal["adherence_score"],
                  sample_anomaly_count=signal["sample_anomaly_count"], sample_evidence=signal["sample_evidence"],
                  evidence_source="参考库匹配" if result.get("prediction_name") or result["score"] is not None else "尚无可评分依据")
    adherence = signal["adherence_score"]
    if adherence is None:
        return result
    model_score = result["model_mismatch_score"]
    result["score"] = max(model_score if model_score is not None else 0, adherence)
    result["evidence_source"] = "参考库匹配、数字样本遵循" if model_score is not None else "数字样本遵循"
    model_reason = result["reason"]
    if result["code"] == "mismatch" and model_score is not None and model_score >= adherence:
        result["reason"] = model_reason + " " + signal["reason"]
        return result
    if adherence >= 90:
        result.update(code="sample_anomaly", label="连续样本不达标", tone="danger")
    else:
        result.update(code="review", label="样本不稳定", tone="warning")
    result["reason"] = signal["reason"] + (" " + model_reason if result["model_mismatch_score"] is not None or "无法区分" in model_reason else "")
    return result
