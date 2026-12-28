# Nemokamas 24/7 kripto stebėjimas (GitHub Actions)

Vienas paleidimas (`python3 run_all.py`) patikrina:
1. ankstyvus kripto signalus (susispaudimas / proveržis LONG, kritimas po pakilimo SHORT, plokščios kainos OI kaupimas);
2. stebimų monetų sąrašą `watchlist.json` (dabar RIVERUSDT LONG: atsitraukimas arba proveržis);
3. Solana memecoin radarą (RugCheck be „danger“ rizikų, ≥300 laikytojų, kaip vietiniame radare; savininko riba yra 50);
4. runnerių radarą: 55–100 dienų SOL/BSC/ETH/Base monetos, ≥50 laikytojų, be kritinių rizikų, su bendruomenės nuorodomis. Tikrinama kas 6 val.

Webhook kviečiamas tik esant tikram signalui. Adresas ir raktas imami iš aplinkos `WEBHOOK_URL` ir `WEBHOOK_SECRET` (antraštė `Authorization: Bearer`). Kode raktų nėra.

## Biržos
Eilė: Bybit → Gate.io → OKX. Bybit atsako HTTP 403 į JAV IP, o GitHub serveriai dažniausiai yra JAV, todėl debesyje paprastai naudojama Gate.io. Gate turi BAN, BEAT ir RIVER. OKX neturi BAN.

## Diegimas
1. Sukurti GitHub paskyrą ir **viešą** (public) repo. Viešame repo Actions minutės nemokamos be limito. Privačiame repo nemokama tik 2 000 min./mėn., o kas 5 min. paleidimas sunaudotų apie 8 600 min./mėn.
2. Įkelti šio aplanko turinį į repo šaknį.
3. Repo → Settings → Secrets and variables → Actions: pridėti `WEBHOOK_URL` ir `WEBHOOK_SECRET`.
4. Skirtuke Actions įjungti workflow ir vieną kartą paleisti rankiniu būdu (galima pažymėti dry_run).
5. Būsena `state.json` saugoma Actions cache, kad pranešimai nesikartotų.

Pastabos:
- GitHub cron `*/5` dažnai vėluoja 5–15 min., ypač valandos pradžioje. Tai ne tikras kas 5 min. laikrodis.
- Viešo repo suplanuoti workflow išsijungia po 60 dienų be veiklos repo. Tada juos reikia vėl įjungti.
- Vietiniai stebėtojai šiame kompiuteryje nepakeisti.
