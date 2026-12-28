# Third-party notices and source scope

The repository contains first-party source, independently authored synthetic fixtures, and screenshots from locally running demonstrations. It includes no dependency distributions, browser binaries, captured provider bundles, third-party job posts or model weights.

| Dependency | Use | Upstream license |
| --- | --- | --- |
| [Pydantic](https://github.com/pydantic/pydantic) | Validated data contracts | MIT |
| [python-docx](https://github.com/python-openxml/python-docx) | Generated Word documents | MIT |
| [openpyxl](https://openpyxl.readthedocs.io/en/stable/) | Generated Excel tracker | MIT |
| [Playwright for Python](https://github.com/microsoft/playwright-python) | Managed local Chrome and dashboard verification | Apache-2.0 |

Python, the installed browser, and transitive libraries are obtained independently under their upstream terms. The screenshot interface uses system fonts. Review the installed distributions separately before redistributing a bundled executable or runtime environment.

LinkedIn, Gmail, and ATS provider names identify the services modeled by synthetic messages and response contracts. The job descriptions, candidate data, forms, acknowledgments and dashboard captures belong to the fixture scenarios.

The project source has no separate open-source license declaration. See [GitHub’s repository licensing documentation](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/licensing-a-repository).

## V4

V4 uses the same Pydantic, python-docx, openpyxl and Playwright dependencies. Its terminal background
(`v4/src/ai_job_engine/dashboard_static/terminal.png`) is drawn from plain shapes by `v4/make_terminal_art.py`, and the
figures and aircraft are drawn by `terminal-art.js`; neither uses outside artwork. The optional local writing
checks call models installed separately through Ollama under their own terms; no weights are included.
