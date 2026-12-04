"""Seed one project with a base and a draft branch for compare-review smoke runs.

Needs DATABASE_URL (asyncpg) and GIT_REPOS_BASE_PATH in the environment, with
migrations applied. Prints the project ID. ``smoke-editor`` owns it and ``smoke-viewer`` is a viewer; select a user with the
X-Smoke-User header on the smoke server.

    uv run python scripts/seed_compare_review_smoke.py
"""

import asyncio
from uuid import uuid4

from sqlalchemy import insert

from ontokit.core.config import settings
from ontokit.core.database import async_session_maker
from ontokit.git.bare_repository import BareGitRepositoryService
from ontokit.models.ai_proposed_statement import AIProposedStatement
from ontokit.models.project import Project, ProjectMember
from ontokit.services.compare_service import statement_hash

EX = "http://example.test/"
PREFIXES = (
    "@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
    "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
    "@prefix ex: <http://example.test/> .\n"
)
BASE = (
    PREFIXES
    + """
ex:Root a owl:Class ; rdfs:label "Root" .
ex:Animal a owl:Class ; rdfs:subClassOf ex:Root ; rdfs:label "Animal" .
ex:Plant a owl:Class ; rdfs:subClassOf ex:Root ; rdfs:label "Plant" .
ex:Dog a owl:Class ; rdfs:subClassOf ex:Animal ; rdfs:label "Dog" .
ex:Fern a owl:Class ; rdfs:subClassOf ex:Plant ; rdfs:label "Fern" .
ex:Moss a owl:Class ; rdfs:subClassOf ex:Plant ; rdfs:label "Moss" .
ex:Fungus a owl:Class ; rdfs:subClassOf ex:Root ; rdfs:label "Fungus" .
"""
)
# Dog moves under Plant (pure move). Moss is removed. Cat is added. Animal's
# label changes, Plant gains a Spanish label, and Cat gets an AI definition.
# Orphan case: Reptile is a draft-added class under Animal. Gecko and Iguana
# are draft-added children whose only parent is Reptile, so rejecting Reptile
# orphans them. Basilisk also has the surviving parent Fungus, so it is not an
# orphan; the preview lists Gecko and Iguana only.
DRAFT = (
    PREFIXES
    + """
ex:Root a owl:Class ; rdfs:label "Root" .
ex:Animal a owl:Class ; rdfs:subClassOf ex:Root ; rdfs:label "Animal kingdom" .
ex:Plant a owl:Class ; rdfs:subClassOf ex:Root ; rdfs:label "Plant", "Planta"@es .
ex:Dog a owl:Class ; rdfs:subClassOf ex:Plant ; rdfs:label "Dog" .
ex:Fern a owl:Class ; rdfs:subClassOf ex:Plant ; rdfs:label "Fern" .
ex:Fungus a owl:Class ; rdfs:subClassOf ex:Root ; rdfs:label "Fungus" .
ex:Cat a owl:Class ; rdfs:subClassOf ex:Animal ; rdfs:label "Cat" ;
    rdfs:comment "A small domesticated feline." .
ex:Reptile a owl:Class ; rdfs:subClassOf ex:Animal ; rdfs:label "Reptile" .
ex:Gecko a owl:Class ; rdfs:subClassOf ex:Reptile ; rdfs:label "Gecko" .
ex:Iguana a owl:Class ; rdfs:subClassOf ex:Reptile ; rdfs:label "Iguana" .
ex:Basilisk a owl:Class ; rdfs:subClassOf ex:Reptile, ex:Fungus ; rdfs:label "Basilisk" .
"""
)


async def main() -> None:
    project_id = uuid4()
    git = BareGitRepositoryService(base_path=settings.git_repos_base_path)
    git.initialize_repository(
        project_id, BASE.encode(), "ontology.ttl", "Smoke", "smoke@example.test", "Seed base"
    )
    git.create_branch(project_id, "draft", "main")
    git.commit_changes(
        project_id, DRAFT.encode(), "ontology.ttl", "Draft changes", branch_name="draft"
    )
    comment = "http://www.w3.org/2000/01/rdf-schema#comment"
    text = "A small domesticated feline."
    async with async_session_maker() as db:
        db.add(
            Project(
                id=project_id,
                name="Compare review smoke",
                owner_id="smoke-editor",
                is_public=True,
                source_file_path="ontology.ttl",
            )
        )
        await db.flush()
        db.add_all(
            [
                ProjectMember(project_id=project_id, user_id="smoke-editor", role="owner"),
                ProjectMember(project_id=project_id, user_id="smoke-viewer", role="viewer"),
            ]
        )
        await db.flush()
        await db.execute(
            insert(AIProposedStatement).values(
                project_id=project_id,
                batch_id=uuid4(),
                branch="draft",
                action="add",
                subject=f"{EX}Cat",
                predicate=comment,
                object_kind="literal",
                object_value=text,
                statement_hash=statement_hash(f"{EX}Cat", comment, "literal", text, None, None),
                source="draft_intake",
                user_id="smoke-editor",
            )
        )
        await db.commit()
    print(project_id)


asyncio.run(main())
