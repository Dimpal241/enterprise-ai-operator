from models import Model

def test_model():
    assert Model() is not None

def test_shared_logic_extracted_to_base():
    from base import Model as BaseModel
    assert BaseModel is Model
