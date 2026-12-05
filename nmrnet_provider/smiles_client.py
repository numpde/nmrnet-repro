"""Bind one generated collection to the original source and trusted settings."""

from provider_core.container_guard import require_container

require_container()

from dataclasses import asdict

from nmrnet_provider.smiles_protocol import prepared_conformers, require_generation_deadline
from nmrnet_provider.smiles import require_smiles_source
from nmrnet_provider.source_call import SourceCall
from nmrnet_provider.source_contribution import SmilesContribution, SmilesInput, construct_smiles


class SmilesClient(SourceCall):
    def __init__(self, *, policy, settings, operation_seconds, require_execution, reporting=None):
        require_generation_deadline(settings, operation_seconds)

        super().__init__(
            policy=policy,
            role="smiles",
            contribution_type=SmilesContribution,
            constructor=construct_smiles,
            startup=asdict(settings),
            seconds=operation_seconds,
            require_execution=require_execution,
            reporting=reporting,
        )

        self.generation_settings = settings

    async def generate(self, source, requested_count):
        text = require_smiles_source(source, requested_count)

        result = await self.invoke(
            SmilesContribution.generate,
            SmilesInput(
                smiles_utf8=text,
                requested_count=requested_count,
            ),
        )

        return prepared_conformers(result.document, source, requested_count, **asdict(self.generation_settings))
