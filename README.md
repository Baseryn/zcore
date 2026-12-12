<p align="center">
  <img src="https://raw.githubusercontent.com/Baseryn/zcore-docs/master/public/banner.png" alt="FastAPI ZCore Framework Logo" width="620">
</p>

<h1 align="center">ZCore</h1>

<p align="center">
  <strong>A NestJS-inspired architectural layer for FastAPI.</strong><br>
  <em>Bring structure to growing applications without replacing FastAPI or sacrificing its flexibility.</em>
</p>

<p align="center">
  <strong>Build with FastAPI. Add ZCore where it helps.</strong>
</p>

<p align="center">
  <a href="https://pypi.org/project/fastapi-zcore-framework/">
    <img src="https://img.shields.io/pypi/v/fastapi-zcore-framework?label=PyPI&color=teal" alt="PyPI Version">
  </a>
  <a href="https://github.com/Baseryn/zcore/blob/master/LICENSE">
    <img src="https://img.shields.io/badge/License-Apache%202.0-blue.svg" alt="License">
  </a>
  <a href="https://github.com/Baseryn/zcore/actions/workflows/test.yml">
    <img src="https://github.com/Baseryn/zcore/actions/workflows/test.yml/badge.svg" alt="Continuous Integration">
  </a>
  <a href="https://zcore.baseryn.com">
    <img src="https://img.shields.io/badge/docs-online-purple" alt="Documentation">
  </a>
  <a href="https://pypi.org/project/fastapi-zcore-framework/">
    <img src="https://img.shields.io/pypi/pyversions/fastapi-zcore-framework?color=teal" alt="Python Versions">
  </a>
</p>

<p align="center">
  <a href="https://zcore.baseryn.com">Documentation</a> ·
  <a href="https://github.com/Baseryn/zcore">GitHub</a> ·
  <a href="https://github.com/Baseryn/zshop">ZShop Example</a> ·
  <a href="https://github.com/Baseryn/zcore/issues">Issues</a>
</p>

---

## What is ZCore?

FastAPI provides a fast, ergonomic foundation for HTTP handling, asynchronous I/O, dependency injection, and Pydantic validation. However, as an application grows into multiple domains, teams often end up rebuilding the same structural infrastructure repeatedly:

- **Application Structure:** Keeping routes, business logic, and persistence separated without introducing unnecessary boilerplate.
- **Transaction Boundaries:** Coordinating writes across multiple repositories and ensuring domain events only fire after a transaction commits.
- **Session & Scope Lifecycles:** Preventing database session leaks across concurrent requests or background tasks.
- **Field-Level Access Control:** Controlling which fields are accepted or exposed per authorization context without maintaining duplicate Pydantic schemas.
- **Modular Lifecycle Management:** Organizing domain modules, cross-domain contracts, and startup/shutdown ordering.

**ZCore is an optional, composable architectural layer built on top of FastAPI, SQLAlchemy 2.0 (Async), and Pydantic V2.**

It does not replace FastAPI, wrap its router in a proprietary layer, or lock you out of native FastAPI/Pydantic capabilities. You can adopt individual primitives—such as `UnitOfWork`, `Zchema`, or the IoC container—where they solve concrete problems, while keeping native FastAPI everywhere else.

---

## Why ZCore Exists

ZCore emerged during the process of migrating and refactoring applications from Django to FastAPI to take advantage of asynchronous performance and concurrency.

As those applications grew, several recurring architectural challenges became difficult to ignore:

- Route handlers gradually accumulated business logic.
- Database session lifecycles became harder to manage across services and background tasks.
- Validation and access-control logic were duplicated across endpoints and schemas.

Introducing familiar patterns—repositories, services, and generic CRUD—helped address the initial friction, but also revealed another pitfall: over-engineering. Simple queries began requiring unnecessary layers, and some services turned into thin pass-through wrappers that added complexity instead of reducing it.

Solving those problems cleanly meant building around a simple principle:

> **The goal is to manage complexity, not to abstract everything.**

ZCore is the result of refining those solutions into principled, reusable building blocks. It draws inspiration from structured frameworks such as NestJS for its modular DI and lifecycle model, while staying idiomatic to Python, FastAPI, SQLAlchemy 2.0, and Pydantic V2.

---

## What ZCore Brings

ZCore focuses on three core architectural pillars:

### 1. Structured Application Architecture

<sub>Organize domain modules cleanly without forcing simple operations through rigid abstractions.</sub>

<details>
<summary><strong>Explore the components</strong></summary>

- **`BaseRouter`:** Configurable CRUD, search, lookup, and schema-introspection endpoints with weighted route sorting and single/composite primary key detection.
- **`BaseService`:** Domain orchestration layer with pre/post lifecycle hooks and `UnitOfWork`-aware transaction handling.
- **`BaseRepository`:** Reusable async SQLAlchemy 2.0 data-access primitives supporting soft deletes, composite keys, and query scoping.
- **`IoCContainer` & `Inject`:** Constructor-based dependency injection with cached signature inspection and explicit Singleton, Scoped, and Transient lifecycles.
- **`Kernel` & `Plugin`:** DAG-based topological startup ordering and fault-isolated shutdown hooks integrated with FastAPI's lifespan.

</details>

### 2. Transaction & Lifecycle Management

<sub>Coordinate multi-repository writes, domain events, and background scopes around reliable boundaries.</sub>

<details>
<summary><strong>Explore the components</strong></summary>

- **`UnitOfWork`:** Depth-aware, re-entrant transaction coordination using database savepoints for nested scopes.
- **Deferred Domain Events:** Buffer domain events during a transaction and dispatch them only after the root commit succeeds.
- **`@background_task` & `background_scope`:** Execute async or sync background jobs with dedicated database sessions and isolated context variables after the HTTP response completes.

</details>

### 3. Context-Aware Data Projection

<sub>Define a schema once and enforce field-level restrictions across validation, serialization, and schema introspection.</sub>

<details>
<summary><strong>Explore the components</strong></summary>

- **`Zchema`:** Domain- and action-aware field pruning driven by `ZContext` (`ctx.restricted_fields` and `__private__`).
- **Mass-Assignment Protection:** Silently strips restricted fields from incoming payloads prior to validation.
- **Output Filtering:** Recursively removes restricted attributes before JSON serialization and appends `Vary: Authorization, Cookie` headers when responses are pruned.
- **Dynamic OpenAPI / JSON Schema Introspection:** Exposes role-aware schemas via `/_schema`.

</details>

---

## Quick Start

### 1. Installation

```bash
pip install "fastapi-zcore-framework[all]"
```

*(Requires Python 3.11+. You can also install targeted extras such as `[postgres]`, `[mysql]`, `[redis]`, `[storage]`, or `[crypto]`.)*

### 2. Initialize a Project

The interactive `zc` CLI configures your workspace, `.env`, and database driver, and scaffolds domain modules:

```bash
# Interactive setup
zc init core_api && cd core_api

# Scaffold a domain module (models, schemas, repositories, services, routers, plugin, tests)
zc startapp tasks
```

### 3. Define Your Domain Model

ZCore uses standard SQLAlchemy 2.0 declarative models. In `tasks/models.py`:

```python
import uuid
from sqlalchemy.orm import Mapped, mapped_column
from zcore import Base, SoftDeleteMixin

class Task(Base, SoftDeleteMixin):
    __tablename__ = "tasks"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(index=True)
    is_completed: Mapped[bool] = mapped_column(default=False)
```

Wire the scaffolded router inside `tasks/plugin.py` (`app.include_router(router_instance.router)`) and register the plugin in `main.py` before `kernel.setup(app)`:

```python
from tasks.plugin import TasksPlugin

kernel.add_plugin(TasksPlugin())
```

### 4. Run the Development Server

```bash
zc run
```

Your application starts at `http://127.0.0.1:8000` with standard endpoints managed by `BaseRouter`:

| Method | Endpoint | Purpose |
| :--- | :--- | :--- |
| `POST` | `/tasks/` | Entity creation |
| `GET` | `/tasks/{id}` | Single-record retrieval (supports single and composite primary keys) |
| `GET` | `/tasks/` | List retrieval with offset or keyset cursor pagination |
| `POST` | `/tasks/search` | Dynamic nested JSON filtering, eager loading, and sorting |
| `POST` | `/tasks/lookup` | Lightweight, column-projected relational lookup (when `lookup_schema` is set) |
| `PUT` / `PATCH` | `/tasks/{id}` | Full and partial updates |
| `DELETE` | `/tasks/{id}` | Soft delete (or physical purge via `?force=true`) |
| `GET` | `/tasks/_schema` | Context-aware JSON schema introspection (`?action=create\|update\|view\|lookup`) |

---

## Core Architectural Components

<details>
<summary><strong>1. Context Shielding & Field-Level Access Control (<code>Zchema</code>)</strong></summary>

### Problem
Maintaining separate Pydantic schemas for every role or access level (`ProductCustomerView`, `ProductInternalView`, `ProductAdminUpdate`) introduces repetitive boilerplate and increases the risk of accidental data exposure.

### Solution
Define your schema once by inheriting from `Zchema`. When fields are marked as restricted in the active request context (`ctx.restricted_fields`) or flagged as `__private__` for unauthenticated requests, ZCore prunes them across:
1. **Input validation:** Discards restricted fields before validation to prevent mass assignment.
2. **Output serialization:** Removes restricted attributes recursively before JSON encoding.
3. **Schema introspection:** Omits restricted properties dynamically when querying `/_schema`.

```python
import uuid
from decimal import Decimal
from zcore import Zchema

class ProductResponse(Zchema):
    __model__ = "products"

    id: uuid.UUID
    name: str
    price: Decimal
    cost_price: Decimal | None = None      # Internal margin
    supplier_notes: str | None = None      # Vendor agreement notes
```

When restricted fields are pruned from a JSON response, `ZCoreAPIRoute` automatically appends `Vary: Authorization, Cookie` so shared HTTP caches or CDNs do not serve privileged representations to unauthorized clients.
</details>

<details>
<summary><strong>2. Atomic Unit of Work & Deferred Domain Events (<code>UnitOfWork</code>)</strong></summary>

### Problem
When business workflows span multiple repositories or services, independent commits risk partial database writes if a later step fails. Dispatching domain events before the database transaction commits can also trigger side effects for changes that later roll back.

### Solution
ZCore provides a depth-aware, re-entrant `UnitOfWork`. Nested scopes flush changes and use database savepoints without prematurely committing, `BaseService` automatically detects active `UnitOfWork` scopes (`uow_managed`), and buffered events are dispatched only after the root commit succeeds:

```python
from zcore import UnitOfWork

async with UnitOfWork(session=self.session, dispatcher=self.dispatcher) as uow:
    # 1. Update inventory
    await self.inventory_service.adjust_stock(product_id, -quantity)
    
    # 2. Persist order entity
    self.session.add(new_order)
    await self.session.flush()

    # 3. Buffer domain event
    # If any error occurs before commit completes, this event is discarded.
    uow.register_event("order.created", {"order_id": str(new_order.id)})
```
</details>

<details>
<summary><strong>3. Constructor-Based Dependency Injection (<code>IoCContainer</code>)</strong></summary>

### Problem
Deeply nested `Depends(...)` chains can become verbose in multi-domain applications, and direct imports between domain repositories risk tight coupling and circular dependencies.

### Solution
ZCore's `IoCContainer` supports constructor-based auto-wiring using type annotations, caching inspected constructor signatures to reduce reflection overhead. It supports Singleton, Scoped, and Transient lifecycles, skips parameters with defaults unless explicitly registered, and detects circular dependencies.

```python
# Pure Python contract (contracts/catalog.py)
from typing import Protocol, runtime_checkable

@runtime_checkable
class ProductContract(Protocol):
    async def adjust_stock(self, product_id: str, delta: int) -> None: ...
```

```python
# Domain implementation (apps/orders/services.py)
from contracts.catalog import ProductContract

class OrderService(BaseService[Orders]):
    # Dependencies are resolved by constructor type hints
    def __init__(self, repository: OrderRepository, inventory: ProductContract):
        super().__init__(model=Orders, repository=repository)
        self.inventory = inventory
```
</details>

<details>
<summary><strong>4. Isolated Background Execution (<code>@background_task</code>)</strong></summary>

### Problem
FastAPI executes background tasks after sending the HTTP response. Passing a request-scoped `AsyncSession` into a background task often causes failures once the request lifecycle closes the session.

### Solution
The `@background_task` decorator creates an independent execution scope (`background_scope`) with a dedicated database session, isolated `ZContext`, and container-resolved dependencies:

```python
import uuid
from zcore import background_task

@background_task
async def generate_invoice_task(
    order_id: uuid.UUID,
    order_repo: OrderRepository,  # Injected with an independent session
) -> None:
    order = await order_repo.get(id=order_id)
    # Operates safely outside of the HTTP request lifecycle
```

*Note: `@background_task` provides in-process scoped execution for post-response tasks; it is not a replacement for distributed task queues (such as Celery or ARQ) when cross-process retries or persistent worker queues are required.*
</details>

<details>
<summary><strong>5. Composite Primary Keys, Search & Keyset Pagination</strong></summary>

- **Composite Primary Keys:** `BaseRepository` and `BaseRouter` natively support composite primary keys and PostgreSQL partitioned tables (e.g., `(id, operation_date)`), using tuple-based lookups (`tuple_(*pks).in_(...)`).
- **Dynamic Search Engine (`SearchEngine`):** Translates structured JSON filter trees (`and`, `or`, `not`, relational dot-paths, and composite tuple filters) into SQLAlchemy queries while enforcing depth limits and `ctx.restricted_fields` policies.
- **Compound Keyset Pagination (`CursorPagination`):** Supports non-primary-key sorting using compound keyset comparisons `(col < val) OR (col == val AND pk < last_pk)` with type coercion for `date`, `datetime`, `UUID`, and numeric types, and redacts restricted sort values from client cursors.
- **Mutual Exclusivity:** `SearchRequest` rejects conflicting pagination modes (422) if both offset (`page > 1`) and keyset (`cursor`) parameters are provided together.
</details>

<details>
<summary><strong>6. Isolated Testing Harness (<code>ZTestClient</code>)</strong></summary>

### Problem
Integration tests that persist to a database often require slow schema teardowns or custom cleanup hooks to prevent test state leakage.

### Solution
`ZTestClient` wraps each test in transactional savepoints, snapshots and restores IoC container bindings and event subscribers, isolates test database URLs from your primary `DATABASE_URL`, and provides clean user/scope mocking:

```python
import pytest
from zcore.testing import ZTestClient
from main import app

@pytest.mark.asyncio
async def test_order_placement_atomicity():
    async with ZTestClient(
        app,
        user_id="test-user-id",
        scopes=["orders:create", "products:view"]
    ) as client:
        response = await client.post("/checkout/orders/", json={"product_id": "test-product"})
        assert response.status_code == 201
    # Transaction changes are rolled back automatically upon context exit
```
</details>

---

## Additional Built-in Subsystems

Alongside its core architectural primitives, ZCore includes optional, decoupled subsystems you can adopt as needed:

- **Security & Auth (`zcore.security`):** `BaseAuth` (JWT verification, user caching, and automatic `ZContext` population), `HasScopes` / `BasePermission`, Argon2id hashing (`Security`), and a fail-fast production `SECRET_KEY` guard.
- **File Storage (`zcore.storage`):** `LocalStorageProvider` with path-traversal protection and upload validators (`SafeMimeTypeValidator` for magic-byte + chunked XSS/executable scanning, `FileExtensionValidator`, and `MaxFileSizeValidator`).
- **Caching (`zcore.cache`):** `BaseCache` with Redis support and an automatic thread-safe in-memory `TTLLRUCache` fallback.
- **Unified Responses & Error Handling (`zcore.exceptions`, `zcore.web`):** Standardized `ResponseWrapper` envelope, `register_exception_handlers(app)`, and `RequestLogMiddleware` with `x-request-id` correlation.
- **Real-Time Streams & Utilities (`zcore.web.streams`, `zcore.utils`):** `StreamManager` (Redis PubSub with bounded per-user queues), `ZDateTime` timezone-aware serialization, and `structlog`-integrated logging (`setup_logging`).

---

## ZCore vs. Native FastAPI

FastAPI is intentionally unopinionated—all of these patterns can be implemented directly in plain FastAPI. ZCore simply provides tested, reusable building blocks so you don't have to maintain that boilerplate yourself.

| Architectural Concern | Native FastAPI | FastAPI with ZCore |
| :--- | :--- | :--- |
| **Application Structure** | Developer-defined conventions and layers | Reusable `BaseRouter` → `BaseService` → `BaseRepository` primitives |
| **Dependency Management** | `Depends()` and custom providers | Constructor-based `IoCContainer` + `Inject[T]` with explicit lifecycles |
| **Transaction Boundaries** | Application-managed session commits | Depth-aware, re-entrant `UnitOfWork` with deferred post-commit events |
| **Data Projection** | Distinct DTOs or manual filtering per role | Context-aware `Zchema` across input, output, and `/_schema` |
| **Modular Lifecycle** | Manual startup/shutdown wiring | DAG-sorted `Plugin` orchestration via `Kernel` |
| **Background Execution** | Native `BackgroundTasks` with manual session management | Isolated `@background_task` execution scopes |
| **Testing Isolation** | Custom fixtures and cleanup scripts | `ZTestClient` with savepoint rollbacks and container/event sandboxing |

---

## Reference Implementation: ZShop

To see how these components fit together in an end-to-end codebase, explore **[ZShop](https://github.com/Baseryn/zshop)**—a modular monolith reference application built with ZCore:

- **Context & Security Inspection:** Active correlation IDs (`x-request-id`), execution profiling, and role-based data projection.
- **Role-Based Schema Pruning:** Confidential attributes (such as supplier costs) dynamically excluded via `Zchema`.
- **Atomic Rollback Demonstration:** Multi-repository rollback behavior during simulated order checkout failures.
- **Contract-Driven Decoupling:** Cross-domain communication via Python `Protocols` (`ProductContract`) instead of direct ORM model imports.

👉 **[Explore the ZShop Reference Codebase](https://github.com/Baseryn/zshop)**

---

## Developer Tooling (`zc` CLI)

ZCore ships with an interactive CLI powered by Questionary and Rich:

```text
$ zc

⚡ ZCore Framework • Modern Modular Monolith
 FastAPI • SQLAlchemy 2.0 • Pydantic V2

? What framework task would you like to perform? 
  ❯ 🧩 startapp   — Scaffold a modular domain app / plugin
    ⚡ run        — Launch Uvicorn development server
    📋 genenv     — Generate template .env from Settings class
    🔑 gensecret  — Generate cryptographically secure SECRET_KEY
    📦 init       — Scaffold a new ZCore project
    🚪 exit       — Exit CLI
```

| Command | Key Options | Purpose |
| :--- | :--- | :--- |
| `zc` | — | Launches interactive dashboard |
| `zc init [name]` | `--db [sqlite\|postgres\|mysql]`, `-y` | Scaffolds project files, `.env`, and optionally initializes `.venv` |
| `zc startapp [name]` | `--template / --no-template`, `--test`, `-y` | Generates architectural layers (models, schemas, repositories, services, routers, plugin, tests) |
| `zc run [app]` | `--host`, `--port`, `--reload`, `--workers`, `--env-file` | Starts Uvicorn with cascading config (`CLI > .env > Defaults`) |
| `zc gensecret` | — | Generates a 64-character cryptographic `SECRET_KEY` |
| `zc genenv` | `-o <output>`, `-f / --force` | Introspects active Pydantic `Settings` and outputs a template `.env` |

---

## Project Status

ZCore is currently in its **Release Candidate** phase as we validate APIs and edge cases prior to `v1.0.0`.

Feedback from teams building real-world FastAPI applications is especially valuable right now:
- Evaluate `UnitOfWork` under nested multi-service workflows, `SearchEngine` queries, or composite primary key models.
- Report edge cases, strict typing issues (`mypy`), or abstractions that feel overly rigid.

👉 **[Submit Issues & Technical Feedback on GitHub](https://github.com/Baseryn/zcore/issues)**

---

## Documentation

| Resource | Description |
| :--- | :--- |
| **[Quick Start Tutorial](https://zcore.baseryn.com/docs/quick-start)** | Project initialization and endpoint setup |
| **[Layer-by-Layer Guide](https://zcore.baseryn.com/docs/quick-learn/step-1)** | Walkthrough of model, repository, service, and router separation |
| **[Architectural Comparisons](https://zcore.baseryn.com/docs/comparisons)** | Technical comparisons with native FastAPI and other frameworks |
| **[How-To Guides](https://zcore.baseryn.com/docs/how-to)** | Practical patterns for keyset pagination, file storage, and caching |
| **[Core Concepts](https://zcore.baseryn.com/docs/core-concepts/context)** | Deep dives into DI auto-wiring, Unit of Work, Kernel DAG, and context shielding |
| **[API Reference](https://zcore.baseryn.com/docs/api-reference/repository)** | Method signatures and parameter details |

---

## Contributing & Security

- **Contributing:** See [CONTRIBUTING.md](CONTRIBUTING.md) for design principles, local setup (`mypy`, `ruff`, `pytest`), and commit conventions.
- **Security:** See [SECURITY.md](SECURITY.md) for our responsible disclosure policy and security defaults.

---

## License

ZCore Framework is open-source software licensed under the **Apache License 2.0**.  
See the [LICENSE](LICENSE) file for details.

---

<p align="center">
  <strong>Build with FastAPI. Add ZCore where it helps.</strong>
</p>

<p align="center">
  <sub>Maintained by <a href="https://github.com/alialfostovar">Ali Alf Ostovar</a> and the <a href="https://github.com/Baseryn">Baseryn</a> open-source community.</sub>
</p>