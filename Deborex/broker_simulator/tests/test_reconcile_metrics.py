from deborex.reconcile import metrics


def test_metrics_pass_and_fail():
    matched = [
        {
            "net_pnl_actual": 100.0,
            "net_pnl_sim": 100.0,
            "eligible_strict": True,
        },
        {
            "net_pnl_actual": -50.0,
            "net_pnl_sim": -50.0,
            "eligible_strict": True,
        },
    ]
    m = metrics(matched)
    assert m["pass_0_1pct"] is True
    assert m["D_net"] == 0.0

    matched[1]["net_pnl_sim"] = -40.0  # $10 error; G=150 → 10/150≈0.0667 > 0.001
    m2 = metrics(matched)
    assert m2["pass_0_1pct"] is False
    assert m2["D_trade"] > 0.001
