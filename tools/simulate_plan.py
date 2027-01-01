"""Local simulation of the marginal quarter plan on live (or saved) HA data.

Usage:
    ./.venv/Scripts/python.exe tools/simulate_plan.py [--out plan.png] [--start "2026-12-31 18:30"]

Fetches the Zonneplan quarter price forecast, the Nexus demand forecast and the
solar ML forecast from the live HA server (HA_TOKEN in ~/.vibe/.env), runs
plan_quarters_marginal with the current 2027 settings, prints a per-quarter table
and writes a graph (price + house demand + planned power + SOC).
"""

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from custom_components.nexus_controller.coordinator import export_deduction  # noqa: E402
from custom_components.nexus_controller.quarter_planner import (  # noqa: E402
    plan_quarters_marginal,
)

TZ = timezone(timedelta(hours=1))  # Europe/Amsterdam winter time
BASE_URL = "https://www.meuleman.eu/api/states/"


def ha_token() -> str:
    env = Path.home() / ".vibe" / ".env"
    for line in env.read_text().splitlines():
        if line.startswith("HA_TOKEN="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("HA_TOKEN not found in ~/.vibe/.env")


def fetch(entity: str) -> dict:
    req = Request(
        BASE_URL + entity, headers={"Authorization": "Bearer " + ha_token()}
    )
    with urlopen(req) as resp:
        return json.load(resp)


def main() -> None:
    # tolerate shells that pass quotes through literally (e.g. cmd.exe)
    sys.argv = [arg.strip("\"'") for arg in sys.argv]
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="plan.png")
    ap.add_argument("--start", default=None, help="local start 'YYYY-MM-DD HH:MM'")
    ap.add_argument("--soc", type=float, default=10.0, help="initial SOC %%")
    ap.add_argument(
        "--value",
        type=float,
        default=None,
        help="stored energy value EUR/kWh (default: live sensor)",
    )
    args = ap.parse_args()

    price = fetch(
        "sensor.zonneplan_current_quarter_hourly_electricity_tariff"
    )["attributes"]["forecast"]
    demand = fetch(
        "sensor.kelder_nexus_controller_verbruiksverwachting_komende_24_uur"
    )["attributes"]["slots"]
    solar_today = fetch(
        "sensor.solar_forecast_ml_hybrid_forecast"
    )["attributes"]["hourly_forecast"]
    solar_tom = fetch(
        "sensor.solar_forecast_ml_forecast_tomorrow"
    )["attributes"]["hours"]

    if args.start:
        start0 = datetime.strptime(args.start, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
    else:
        now = datetime.now(UTC)
        start0 = (now + timedelta(minutes=15)).replace(
            minute=0, second=0, microsecond=0
        ).astimezone(TZ)
        start0 = start0.replace(minute=start0.minute // 15 * 15)

    pmap = {
        datetime.fromisoformat(f["start_date"]).astimezone(UTC): (
            f["price_tax_included"]["amount"] / 1e7,
            f["price_tax_excluded"]["amount"] / 1e7,
        )
        for f in price
    }
    dmap = {datetime.fromisoformat(s["start"]).astimezone(UTC): s["total_w"] for s in demand}

    def solar_kwh(t: datetime) -> float:
        day = t.astimezone(TZ).date()
        hour = t.astimezone(TZ).strftime("%H:00")
        table = solar_today if day == datetime.now(TZ).date() else solar_tom
        return table.get(hour, 0.0) / 4.0

    quarters, prices, taxes, house, solar = [], [], [], [], []
    q = start0
    while q.astimezone(UTC) in pmap:
        incl, excl = pmap[q.astimezone(UTC)]
        quarters.append(q)
        prices.append(incl)
        taxes.append(export_deduction(incl, incl - excl))
        house.append(dmap.get(q.astimezone(UTC)))
        solar.append(solar_kwh(q))
        q += timedelta(minutes=15)
    n = len(prices)
    if not n:
        raise SystemExit("no forecast quarters from start")

    result = plan_quarters_marginal(
        prices,
        capacity_kwh=20.48,
        initial_soc_pct=args.soc,
        min_soc_pct=10.0,
        max_power_w=10000.0,
        efficiency=0.97,
        min_profit_eur_per_kwh=0.06,
        export_tax_eur_per_kwh=taxes[0],
        initial_value_eur_per_kwh=(
            args.value
            if args.value is not None
            else float(
                fetch("number.kelder_nexus_controller_waarde_opgeslagen_energie")["state"]
            )
        ),
        export_taxes_eur_per_kwh=taxes,
        solar_kwh=solar,
        durations_hours=[0.25] * n,
        export_reserve_soc_pct=30.0,
        replenish_to_soc_pct=30.0,
        house_forecast_w=house,
        nom_charge_min_surplus_w=0.0,
        nom_discharge_min_demand_w=0.0,
    )

    print(
        f"start {quarters[0]:%Y-%m-%d %H:%M}  quarters={n}  "
        f"profit={result.profit_eur:.3f} EUR  final SOC={result.soc_pct[-1]:.2f}%"
    )
    print(f"{'time':>6} {'price':>6} {'house':>6} {'power':>8} {'soc':>6}  src")
    for i, t in enumerate(quarters):
        pw = result.power_w[i]
        bar = ""
        if pw != 0:
            bar = "#" * max(1, int(abs(pw) / 500))
            if pw < 0:
                bar = "-" + bar
        print(
            f"{t:%d %H:%M} {prices[i]:6.3f} {(house[i] or 0):6.0f} {pw:8.1f} "
            f"{result.soc_pct[i]:6.2f}  {result.charge_source[i]:4} {bar}"
        )

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(3, 1, figsize=(14, 9), sharex=True)
    x = range(n)
    axes[0].plot(x, prices, label="price incl (EUR/kWh)", color="tab:blue")
    epex = [p - t for p, t in zip(prices, taxes, strict=True)]
    axes[0].plot(x, epex, label="epex", color="tab:cyan")
    axes[0].set_ylabel("EUR/kWh")
    axes[0].legend(loc="upper left")
    axes[1].plot(x, [h or 0 for h in house], label="house W", color="tab:gray")
    axes[1].bar(x, result.power_w, label="plan W (+discharge/-charge)", color="tab:orange")
    axes[1].set_ylabel("W")
    axes[1].legend(loc="upper left")
    axes[2].plot(x, result.soc_pct, label="SOC %", color="tab:green")
    axes[2].axhline(30, color="red", ls="--", lw=1, label="reserve 30%")
    axes[2].axhline(10, color="black", ls=":", lw=1, label="min 10%")
    axes[2].set_ylabel("SOC %")
    axes[2].set_ylim(0, 105)
    axes[2].legend(loc="upper left")
    axes[2].set_xticks(list(x)[::4])
    axes[2].set_xticklabels([f"{t:%d %H:%M}" for t in quarters][::4], rotation=45, ha="right")
    fig.tight_layout()
    fig.savefig(args.out, dpi=110)
    print(f"graph written to {args.out}")


if __name__ == "__main__":
    main()
