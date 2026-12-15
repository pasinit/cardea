"""Host-owner file of rubrics (Sellable 7b).

One private JSON file, named by `CARDEA_RUBRIC_CONFIG` (default `/etc/cardea/rubrics.json`):

```json
{"rubrics": [{"applies_to": "dev-team.dev", "threshold": 0.8, "max_retries": 2,
              "budget": 1.5, "checks": ["tests_added", {"name": "scope", "weight": 2}]}]}
```

Each block is read by `cardea.service.rubric.parse_rubric`; anything unclear refuses the
whole file. The grader never sees or edits it.
"""

import json
import os
from pathlib import Path
from typing import Any

from cardea.service.database import Fault, private_file
from cardea.service.rubric import Rubric, RubricError, parse_rubric


def load(path: Path | None = None) -> tuple[Rubric, ...]:
    location = path or Path(os.environ.get("CARDEA_RUBRIC_CONFIG", "/etc/cardea/rubrics.json"))
    try:
        data: Any = json.loads(private_file(location))
        blocks = data["rubrics"]
        rubrics = tuple(parse_rubric(block) for block in blocks)
    except (ValueError, KeyError, TypeError):
        # RubricError is a ValueError. Never echo the file or the error.
        raise Fault("rubric_config_invalid", "The rubric configuration is invalid", 500) from None
    names = [r.applies_to for r in rubrics]
    if len(set(names)) != len(names):
        raise Fault("rubric_config_invalid", "The rubric configuration is invalid", 500)
    return rubrics


__all__ = ["RubricError", "load"]
