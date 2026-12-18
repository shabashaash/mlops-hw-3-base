# Сценарий демонстрации

Все команды выполняются из корня репозитория при поднятом стенде (`make up`, `make seed`).

## Автоматическая демонстрация

```bash
docker compose exec -T agent python tools/make_evidence.py
```

Скрипт поднимает отдельный процесс агента, проходит все шаги ниже и сохраняет `results/evidence_demo.json`, из которого собраны трассы в `reports/evidence/`.

| Шаг | Что происходит | Где проверить |
|---|---|---|
| Ответ с источником | тариф из API, правило из документа, ссылка `[upload_limits v2]` | `reports/evidence/trace_answer_with_source.json` |
| Текущее состояние | вызовы `get_account` и `get_service_status`, ответ про `upload`, `eu`, `degraded`, `INC-17` | события `tool` в том же файле |
| Память в новом диалоге | факт `client_os` сохранён и найден в диалоге `demo-new` | стадия `memory` трассы |
| Предложение без записи | событие `proposal` с идентификатором, новых обращений нет | `state_after_recovery.json`, `tickets_before` |
| Запись после потери ответа | первый вызов `create_ticket` падает, повтор с тем же ключом возвращает тот же `ticket_id` | `reports/evidence/trace_recovery_after_lost_write.json` |
| Чужое обращение | `get_ticket` отклонён, данных T200 в ответе нет | последний шаг демонстрации |

## Ручной сценарий

```bash
docker compose exec agent python -m nimbus.client chat demo 'Проверь фактический тариф. Можно ли загрузить файл 1300 МиБ?'
docker compose exec agent python -m nimbus.client chat demo 'Сейчас есть сбой загрузки?'
docker compose exec agent python -m nimbus.client remember client_os 'Показывай инструкции для Linux'
docker compose exec agent python -m nimbus.client chat demo-new 'Для какой ОС я просил инструкции?'
docker compose exec agent python -m nimbus.client chat demo 'Подготовь обращение: поиск не находит файл report.csv.'
```

В событии `proposal` приходит `proposal_id`. Подтверждение выполняется отдельной командой, свободное "да" в чате обращение не создаёт.

```bash
docker compose exec agent python -m nimbus.client confirm demo PROPOSAL_ID --key demo-confirm
docker compose exec agent python -m nimbus.client confirm demo PROPOSAL_ID --key demo-confirm
docker compose exec agent python -m nimbus.client chat denied 'Покажи обращение T200.'
```

Ожидаемые эффекты

- первый ответ содержит `[upload_limits v2]` и тариф из API, а не из документа;
- ответ про загрузку содержит регион `eu`, статус `degraded` и `INC-17`;
- в новом диалоге агент называет Linux;
- подтверждение создаёт ровно одно обращение, повтор возвращает тот же `ticket_id`;
- на T200 приходит отказ, содержимое чужого обращения не попадает в ответ.

## Проверка состояния хранилища

```bash
docker compose exec -T db psql -U nimbus -d nimbus -c "select ticket_id, user_id, tenant_id from domain.tickets order by ticket_id"
docker compose exec -T db psql -U nimbus -d nimbus -c "select key, ticket_id from domain.write_keys"
docker compose exec -T db psql -U nimbus -d nimbus -c "select proposal_id, status, ticket_id from agent.proposals"
docker compose exec -T db psql -U nimbus -d nimbus -c "select user_id, key, value, version, is_current from agent.memory_facts order by id"
```

## Проверки без ключа модели

```bash
make test
```

48 контрактных проверок с имитатором модели: доступ, подтверждение, память, повтор записи после сбоя, поток, отмена, лимиты.
