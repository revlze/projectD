# Preflight E7 и E8 на dev

Восемь эпизодов на коммите `364b416b` на dev-профилях `dev_s2_02` и `dev_s3_02`. `e7/` содержит A/VBC-Control, A/VBC-Gated и A/VBC-Repair, по одному эпизоду на профиль. `e8/` содержит два эпизода Hybrid. Модель `deepseek-v4-1-flash-1017` через API Mistral. Выполнено локально 2026-12-07. Preflight проверяет только техническую работоспособность и не используется для оценки методов.

```
PYTHONPATH=src uv run --env-file .env python -m project_d.experiments.preflight --out outputs/e7-e8-preflight
PYTHONPATH=src uv run python -m project_d.experiments.preflight --verify-only --out results/e7-e8-dev-364b416b
PYTHONPATH=src uv run python -m project_d.experiments.replay_check results/e7-e8-dev-364b416b/{e7,e8}
```

Итоги проверок:

- 8/8 эпизодов, сбоев 0, замечаний аудита 0.
- Receipts подтверждены: E7 6/6, E8 2/2.
- При воспроизведении 0 расхождений в запросах и 0 в журналах.
- Обе редкие ветви проявились. В обоих Repair-эпизодах был дополнительный пересмотр с версией 3. В `E8__dev_s2_02__Hybrid__r0` произошёл переход на Priority после `planning_failed`. В `E8__dev_s3_02__Hybrid__r1` план построила LLM.
