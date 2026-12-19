# Приостановка исследований

В обоих профилях Paper выключены shadow_parallel_lab_enabled, shadow_conditional_lab_enabled, shadow_conditional_lab_v2_enabled, p8_shadow_enabled и shadow_revalidation_enabled. MEAN_REVERSION остаётся только в Shadow. Для P7/P8 отдельного таймера нет. После применения конфигурации новые сигналы этих серий прекращаются, ранее открытые позиции сопровождает paper-monitor-v2-1.

## Отдельные службы V2 и V3

В версиях, запущенных на сервере, settings.json и исходники входят в проверку неизменности. Сохраняйте прежние каталоги code, data, архивы, настройки и манифесты. При развёртывании разместите scripts/diversified_exit_only.py в /root/bot_v2_1/scripts. Скопируйте два каталога scripts/diversified*.service.d с exit-only.conf в /etc/systemd/system и выполните `systemctl daemon-reload`. Переопределение сохраняет блокировку, окружение и код исполнения исходной серии. Оно разрешает обновление выходов без сканирования, новых записей и удаления данных.

Оставьте таймеры активными до закрытия всех позиций. Проверьте в обоих data/status.json признак admissions_paused, отсутствие ошибок и сверяйте с positions WHERE status='OPEN'. В момент выгрузки оставалось 8 открытых V2 и 2 V3. Проверьте финальную обработку исходов зависимыми исследованиями и отсутствие ожидающих пар. Затем отключите таймеры источников и потребителей.

```sh
systemctl disable --now diversified-shadow.timer diversified-v3-shadow.timer
systemctl disable --now sweep-structure-shadow.timer sweep-h1-shadow.timer range-oi-flow-shadow.timer range-profit-protection-shadow.timer
```

Сохраните статус последних серий. После остановки таймеров метки обновления перестанут меняться. Оставьте включённым обслуживание истории. Возобновление требует снятия этих двух переопределений, повторного daemon-reload и включения соответствующих таймеров. Отметьте интервал паузы в отчёте.
