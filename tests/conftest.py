import pytest
from faker import Faker


@pytest.fixture
def fake() -> Faker:
    # Fixed seed keeps generated test data reproducible; it is never written to run evidence.
    faker = Faker()
    faker.seed_instance(20261205)
    return faker
