import astroid
import pytest

from tools.pylint import NotBooleanChecker


@pytest.mark.parametrize(('constructor', 'reports'), [('list', 1), ('bool', 0)])
def test_not_on_constructor(pylint_test_linter, constructor, reports):
    checker = NotBooleanChecker(linter=pylint_test_linter)
    checker.visit_unaryop(astroid.extract_node(f'not {constructor}([])'))
    assert len(checker.linter.release_messages()) == reports


def test_detect_list_as_nonboolean_not(pylint_test_linter):
    checker = NotBooleanChecker(linter=pylint_test_linter)
    node = astroid.extract_node("""
    a = []
    not a #@
    """)
    checker.visit_unaryop(node)
    messages = checker.linter.release_messages()
    assert len(messages) == 1


def test_detect_dict_as_nonboolean_not(pylint_test_linter):
    checker = NotBooleanChecker(linter=pylint_test_linter)
    node = astroid.extract_node("""
    a = {}
    not a #@
    """)
    checker.visit_unaryop(node)
    messages = checker.linter.release_messages()
    assert len(messages) == 1


def test_boolean_does_not_trigger_checker(pylint_test_linter):
    checker = NotBooleanChecker(linter=pylint_test_linter)
    node = astroid.extract_node("""
    a = False
    not a #@
    """)
    checker.visit_unaryop(node)
    messages = checker.linter.release_messages()
    assert len(messages) == 0


def test_isinstance_does_not_trigger_checker(pylint_test_linter):
    checker = NotBooleanChecker(linter=pylint_test_linter)
    node = astroid.extract_node("""
    a = 5
    not isinstance(a, str) #@
    """)
    checker.visit_unaryop(node)
    messages = checker.linter.release_messages()
    assert len(messages) == 0


def test_boolean_function_does_not_trigger_checker(pylint_test_linter):
    checker = NotBooleanChecker(linter=pylint_test_linter)
    node = astroid.extract_node("""
    def foo() -> bool:
        return True
    not foo() #@
    """)
    checker.visit_unaryop(node)
    messages = checker.linter.release_messages()
    assert len(messages) == 0


def test_subscript_function_does_not_crash_checker(pylint_test_linter):
    checker = NotBooleanChecker(linter=pylint_test_linter)
    node = astroid.extract_node("""
    def foo() -> Optional[object]:
        return object()
    not foo() #@
    """)
    checker.visit_unaryop(node)
    messages = checker.linter.release_messages()
    assert len(messages) == 0
