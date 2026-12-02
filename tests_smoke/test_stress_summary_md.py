import os, sys, tempfile, shutil, zipfile, subprocess, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

root = tempfile.mkdtemp(prefix="stress_summary_md_")
try:
    repo = pathlib.Path(__file__).resolve().parents[1]
    out_dir = os.path.join(root, "stress_out")
    zip_name = "stress_summary_md.zip"
    cmd = [
        sys.executable, str(repo / "stress_runner.py"),
        "--rounds", "2", "--parallel", "--workers", "2",
        "--dry-run", "--clean", "--out-dir", out_dir, "--zip", zip_name,
    ]
    cp = subprocess.run(cmd, cwd=str(repo), text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
    assert cp.returncode == 0, cp.stdout
    zip_path = os.path.join(out_dir, zip_name)
    assert os.path.exists(zip_path), zip_path
    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
        assert "stress_summary.md" in names, sorted(names)
        assert "summary.csv" in names and "failure_events.csv" in names and "manifest.json" in names
        md = zf.read("stress_summary.md").decode("utf-8")
    assert "# Stress Run Summary" in md, md
    assert "## Overall result" in md, md
    assert "## Per-round summary" in md, md
    assert "| rounds | 2 |" in md, md
    assert "| 1 | dry_run_done | 0 | done=1 | 1 | 0 | 1 |" in md, md
    assert "No failure events collected." in md, md
    print("stress summary markdown smoke ok")
finally:
    shutil.rmtree(root)
