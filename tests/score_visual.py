"""Offline scoring of synthetic outputs only. Never opens original documents."""

import csv
import json
import sys
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path


def norm(value):
    if value is None or value == "":
        return None
    text = str(value).strip().upper()
    if text.startswith("="):
        return text.replace(" ", "")
    try:
        return Decimal(text)
    except InvalidOperation:
        return text


def compare(kit, dest):
    expected = json.loads((kit / "标准答案.json").read_text())
    expected["P1"] = {
        "报告编号": "QZ-7104",
        "款号": "LT-018",
        "数量": 147,
        "单价": 4.35,
        "金额": 639.45,
        "原判定": "PASS",
        "复核判定": "HOLD",
        "签发日期": "2027-02-17",
    }
    totals = defaultdict(Counter)
    results = []
    usage = defaultdict(Counter)
    for k, answers in expected.items():
        sample = json.loads((dest / (k + ".json")).read_text())
        att = sample["attachment"]
        score = sample["score"]
        values = score.get("values", {})
        proof = score.get("evidence", {})
        marks = Counter()
        refs = att.get("facts", [])
        for name in dict.fromkeys([*answers, *values]):
            val = values.get(name)
            target = answers.get(name)
            ref = proof.get(name)
            if target is None:
                status = "empty" if norm(val) is None else "extra"
            elif norm(val) is None:
                status = "missing"
            elif norm(val) != norm(target):
                status = "wrong"
            else:
                status = "hit"
            valid = type(ref) is int and 1 <= ref <= len(refs)
            marks[status] += 1
            if status == "hit" and valid:
                marks["pointer"] += 1
            quote = refs[ref - 1] if valid else {}
            if name in answers and target is None:
                marks["negative_empty"] += status == "empty"
            if target is not None:
                for prefix, label, kinds in [
                    ("批注", "note", ("note:comment:", "note:threadedComment:")),
                    ("修订", "revision", ("note:revision:",)),
                ]:
                    if name.startswith(prefix):
                        marks[label + "_" + status] += 1
                        if status == "hit" and quote.get("location", "").startswith(
                            kinds
                        ):
                            marks[label + "_pointer"] += 1
            results.append(
                [
                    k,
                    name,
                    target,
                    val,
                    status,
                    ref,
                    quote.get("location"),
                    quote.get("quote"),
                ]
            )
        group = "pdf" if k == "P1" else "office"
        for stage, c in sample["usage"]:
            usage[(group, stage)].update(c)
            usage[(group, stage)]["calls"] += 1
        totals[group].update(marks)
        totals[group].update({"seconds": sample["seconds"], "total": sample["total"]})
        print(
            k,
            dict(marks),
            att.get("status"),
            sample["result"].get("state"),
            round(sample["seconds"], 2),
            sample["counts"],
        )
    print(dict(totals))
    print(dict(usage))
    with (dest / "compare.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["样本", "字段", "基准", "模型", "判定", "引用号", "位置", "证据"])
        for row in results:
            w.writerow(
                [
                    "'" + x
                    if isinstance(x, str)
                    and x.lstrip().startswith(("=", "+", "-", "@"))
                    else x
                    for x in row
                ]
            )


if __name__ == "__main__":
    compare(Path(sys.argv[1]), Path(sys.argv[2]))
