# WAYNE Autopilot

Motor local de metas persistentes e rotinas agendadas para o aplicativo desktop WAYNE.

## Limites de execução

O Autopilot agenda, persiste e registra checkpoints de metas. Ele **não executa shell, código arbitrário, compras, publicações, mensagens, deploys ou ações externas**. O consumidor injeta um processador explícito; o WAYNE liga esse processador ao seu roteador de IA para produzir análises e próximos passos, não para executar ações no sistema.

## Princípios

- SQLite local, sem serviço externo obrigatório.
- Agendamento único, diário ou semanal.
- Recuperação de lease após encerramento inesperado.
- Uma execução por meta por vez, com transações SQLite.
- Repetição limitada; três falhas consecutivas pausam a meta.
- Resultado e erro com limites e redação de padrões comuns de credenciais.
- Runner em thread daemon, iniciado e encerrado pelo ciclo de vida do WAYNE.

## Instalação

O pacote é consumido pelo WAYNE Desktop como dependência Python. Para desenvolvimento:

```bash
python -m pip install -e ".[dev]"
pytest -q
ruff check wayne_autopilot tests
```

## API mínima

```python
from wayne_autopilot import Autopilot, GoalStore

store = GoalStore("wayne_autopilot.sqlite3")
autopilot = Autopilot(store, processor=lambda goal: "checkpoint preparado")
goal = autopilot.add_goal("Revisar projeto", "Verificar riscos e próximos passos.", cadence="daily")
autopilot.start()
```

O processador deve devolver texto. Qualquer ação externa continua fora do escopo do pacote e deve ser implementada no consumidor sob política própria e aprovação humana.
