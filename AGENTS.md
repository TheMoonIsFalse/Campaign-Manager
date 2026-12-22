# Project instructions

This project must remain independently maintainable and portable between AI coding assistants, development environments, and host operating systems.

Do not allow critical architectural knowledge, implementation decisions, or development progress to exist exclusively within AI conversation history.

Maintain all relevant project documentation alongside the source code. Update documentation whenever significant features, schemas, dependencies, or architectural decisions change.

The application must remain fully functional without an AI model, external AI service, or internet connection.

AI capabilities may be implemented as optional, modular components, including embedded local inference, externally hosted local models, or configurable cloud providers.

Prioritize data integrity, portability, modularity, maintainability, automated testing, and user experience over rapid feature accumulation.

When legacy source code becomes available, treat it as a reference implementation. Evaluate existing functionality before migrating code, and do not overwrite working implementations or user data without explicit approval.

Changes that were discussed but not built, or are waiting on something, are listed under "Waiting" in [docs/STATUS.md](docs/STATUS.md). Keep that list current.
