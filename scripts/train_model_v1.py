"""train_model_v1.py —— 一条命令把「重建面板 → 造样本 → 训练模型」串起来

为什么要有它：界面（可视化选股器 v32）里点「训练模型」不能只跑 lgb_rank_train.py，
否则用的还是 12 月份的老面板。这里把三步串好，并且**在覆盖生产模型前自动备份**
rank_model.txt 与 train_meta.json，符合项目「先备份再改」的铁律。

用法：
    python 工具\\train_model_v1.py                     # 面板 → 样本 → 训练（全流程）
    python 工具\\train_model_v1.py --skip-panel        # 面板不变，只重造样本 + 训练
    python 工具\\train_model_v1.py --skip-panel --skip-sample   # 只重训
    python 工具\\train_model_v1.py --backup-only       # 只做模型备份，不训练
    python 工具\\train_model_v1.py --limit 50          # 只取 50 只股票（联通测试）

产物：
    out\\train_panel.csv、out\\train_sample.csv、out\\model\\rank_model.txt、
    out\\model\\train_meta.json、out\\model\\train_report.json（本次结果，界面读它算周期）
    备份：归档\\代码备份\\rank_model_备份_<时间戳>.txt 等
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(BASE_DIR, "out")
MODEL_DIR = os.path.join(OUT_DIR, "model")
ARCHIVE = os.path.join(BASE_DIR, "archive", "model_backup")
MANIFEST = os.path.join(ARCHIVE, "_manifest.csv")

MODEL_PATH = os.path.join(MODEL_DIR, "rank_model.txt")
META_PATH = os.path.join(MODEL_DIR, "train_meta.json")
REPORT_PATH = os.path.join(MODEL_DIR, "train_report.json")


def sha256(path, buf=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(buf)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def backup_file(path):
    """把文件备份进 归档\\代码备份\\，校验哈希并写台账。返回备份路径或 None。"""
    if not os.path.exists(path):
        return None
    os.makedirs(ARCHIVE, exist_ok=True)
    stem, ext = os.path.splitext(os.path.basename(path))
    ts = time.strftime("%Y%m%d_%H%M%S")
    dest = os.path.join(ARCHIVE, f"{stem}_备份_{ts}{ext}")
    n = 2
    while os.path.exists(dest):
        dest = os.path.join(ARCHIVE, f"{stem}_备份_{ts}_{n}{ext}")
        n += 1
    shutil.copyfile(path, dest)
    h_src, h_dst = sha256(path), sha256(dest)
    if h_src != h_dst:
        raise RuntimeError(f"备份校验失败：{dest}")
    new = not os.path.exists(MANIFEST)
    with open(MANIFEST, "a", encoding="utf-8", newline="") as f:
        if new:
            f.write("时间,原文件,备份,sha256,字节\n")
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')},{path},{dest},{h_dst},"
                f"{os.path.getsize(dest)}\n")
    print(f"  已备份：{dest}")
    return dest


def backup_model():
    print("[备份] 生产模型与元信息")
    b1 = backup_file(MODEL_PATH)
    b2 = backup_file(META_PATH)
    if not b1:
        print("  （当前没有模型文件，属于首次训练，无需备份）")
    return b1, b2


def run_step(title, cmd):
    print("=" * 68)
    print(f"【{title}】开始｜{time.strftime('%H:%M:%S')}")
    t0 = time.time()
    env = dict(os.environ, PYTHONUNBUFFERED="1", TQDM_DISABLE="1")
    p = subprocess.Popen(cmd, cwd=BASE_DIR, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                         errors="replace", bufsize=1, env=env)
    for line in p.stdout:
        print("  " + line.rstrip()[:400], flush=True)
    rc = p.wait()
    print(f"【{title}】{'完成' if rc == 0 else '失败'}｜退出码 {rc}"
          f"｜用时 {(time.time()-t0)/60:.1f} 分", flush=True)
    return rc


def main():
    ap = argparse.ArgumentParser(description="重建面板 → 造样本 → 训练模型（带自动备份）")
    ap.add_argument("--skip-panel", action="store_true")
    ap.add_argument("--skip-sample", action="store_true")
    ap.add_argument("--backup-only", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="只取前 N 只股票（测试用）")
    ap.add_argument("--out-model", default="", help="模型输出路径（测试用，默认生产路径）")
    args = ap.parse_args()

    pyexe = sys.executable
    t_all = time.time()
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    steps = []

    backup_model()
    if args.backup_only:
        return 0

    # 1) 面板
    if not args.skip_panel:
        cmd = [pyexe, os.path.join("scripts", "rebuild_panel_v1.py")]
        if args.limit:
            cmd += ["--limit", str(args.limit)]
        steps.append(("重建训练面板（本地 K 线）", cmd))

    # 2) 样本
    if not args.skip_sample:
        steps.append(("构造训练样本", [pyexe, os.path.join("scripts", "build_train_sample.py")]))

    # 3) 训练
    cmd = [pyexe, os.path.join("scripts", "lgb_rank_train.py")]
    if args.out_model:
        cmd += ["--out", args.out_model]
    steps.append(("LightGBM 训练", cmd))

    results = []
    ok_all = True
    for title, cmd in steps:
        rc = run_step(title, cmd)
        results.append({"step": title, "rc": rc})
        if rc != 0:
            ok_all = False
            break

    report = {
        "started_at": started,
        "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "ok": ok_all,
        "duration_min": round((time.time() - t_all) / 60, 1),
        "steps": results,
    }
    os.makedirs(MODEL_DIR, exist_ok=True)
    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print("=" * 68)
    if ok_all:
        print("训练完成。建议接着跑一次回测确认指标没退化：")
        print("  python lgb_backtest_v1.py --from 2026-03-05")
    else:
        print("训练未完成，失败步骤见上。生产模型未被破坏（失败前的备份在 归档\\代码备份\\）。")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
