import os, sys, tempfile, shutil, json, csv
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import replay_bench as RB

root = tempfile.mkdtemp(prefix='replay_pairwise_')
try:
    rows = [
        {'id': 's1', 'kind': 'contract', 'floor_pass': 2, 'floor_ran': 3, 'broker_pass': 0, 'broker_ran': 3, 'legacy_pass': 0, 'legacy_ran': 3},
        {'id': 's2', 'kind': 'contract', 'floor_pass': 0, 'floor_ran': 3, 'broker_pass': 3, 'broker_ran': 3, 'legacy_pass': 0, 'legacy_ran': 3},
        {'id': 's3', 'kind': 'timeout', 'floor_pass': 3, 'floor_ran': 3, 'broker_pass': 3, 'broker_ran': 3, 'legacy_pass': 0, 'legacy_ran': 3},
        {'id': 's4', 'kind': 'timeout', 'floor_pass': 0, 'floor_ran': 3, 'broker_pass': 0, 'broker_ran': 3, 'legacy_pass': 0, 'legacy_ran': 3},
        {'id': 's5', 'kind': 'collection', 'floor_pass': '', 'floor_ran': 0, 'broker_pass': 3, 'broker_ran': 3, 'legacy_pass': 0, 'legacy_ran': 3},
    ]
    stats = RB.replay_pairwise_stats(rows, ['floor', 'broker', 'legacy'], samples=3)
    assert stats['threshold'] == 2, stats
    fb = next(p for p in stats['pairs'] if p['a'] == 'floor' and p['b'] == 'broker')
    assert fb['counts']['compared'] == 4 and fb['counts']['skipped'] == 1, fb
    assert fb['counts']['both_pass'] == 1 and fb['counts']['both_fail'] == 1, fb
    assert fb['counts']['only_floor'] == 1 and fb['counts']['only_broker'] == 1, fb
    assert fb['winner'] == 'tie', fb
    assert abs(fb['mcnemar']['p_exact'] - 1.0) < 1e-9, fb
    fl = next(p for p in stats['pairs'] if p['a'] == 'floor' and p['b'] == 'legacy')
    assert fl['winner'] == 'floor' and fl['counts']['only_floor'] == 2, fl
    gate_ok = RB.evaluate_pairwise_gate(stats, baseline='legacy', candidate='broker', min_compared=5, min_net_wins=3)
    assert gate_ok['passed'] is True, gate_ok
    assert gate_ok['checks'][0]['candidate_net_wins'] == 3, gate_ok
    gate_fail = RB.evaluate_pairwise_gate(stats, baseline='floor', candidate='broker', min_compared=5, fail_on_regression=True)
    assert gate_fail['passed'] is False and 'compared 4 < min_compared 5' in gate_fail['failures'][0], gate_fail
    gate_rendered = RB.render_pairwise_gate(gate_fail)
    assert 'replay compare gate: FAIL' in gate_rendered, gate_rendered
    rendered = RB.render_pairwise_stats(stats)
    assert 'pairwise policy comparison' in rendered and 'McNemar exact p=' in rendered, rendered

    json_path = os.path.join(root, 'replay.json')
    out_path = os.path.join(root, 'pairwise.json')
    with open(json_path, 'w', encoding='utf-8') as f:
        json.dump({'results': {'floor': {}, 'broker': {}, 'legacy': {}}, 'per_scenario': rows}, f)
    rc = RB.cmd_compare(type('Args', (), {'src': json_path, 'policy': '', 'samples': 3, 'json_out': out_path})())
    assert rc == 0 and os.path.exists(out_path)
    loaded = json.load(open(out_path, encoding='utf-8'))
    assert len(loaded['pairs']) == 3 and loaded['threshold'] == 2, loaded
    assert loaded['gate']['passed'] is True, loaded

    csv_path = os.path.join(root, 'replay.csv')
    with open(csv_path, 'w', encoding='utf-8', newline='') as f:
        cols = ['id', 'kind', 'floor_pass', 'floor_ran', 'broker_pass', 'broker_ran']
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for row in rows:
            w.writerow({k: row[k] for k in cols})
    csv_out = os.path.join(root, 'pairwise_csv.json')
    rc2 = RB.main(['compare', csv_path, '--samples', '3', '--json', csv_out])
    assert rc2 == 0 and os.path.exists(csv_out)
    loaded2 = json.load(open(csv_out, encoding='utf-8'))
    assert loaded2['pairs'][0]['a'] == 'floor' and loaded2['pairs'][0]['b'] == 'broker', loaded2
    fail_out = os.path.join(root, 'pairwise_fail.json')
    rc3 = RB.main(['compare', csv_path, '--samples', '3', '--baseline', 'floor', '--candidate', 'broker',
                   '--min-compared', '5', '--json', fail_out])
    assert rc3 == 1 and os.path.exists(fail_out)
    failed = json.load(open(fail_out, encoding='utf-8'))
    assert failed['gate']['passed'] is False and failed['gate']['checks'][0]['compared'] == 4, failed
    print('replay pairwise smoke ok')
finally:
    shutil.rmtree(root)
