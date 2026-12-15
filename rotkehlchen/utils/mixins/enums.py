from abc import ABCMeta, abstractmethod
from enum import Enum, EnumMeta
from typing import Any, ClassVar, Self, TypeVar

from rotkehlchen.errors.serialization import DeserializationError

T = TypeVar('T')


class ABCEnumMeta(EnumMeta, ABCMeta):
    """Taken from https://stackoverflow.com/questions/56131308/create-an-abstract-enum-class"""
    def __new__(cls: type[T], *args: Any, **kw: Any) -> T:
        abstract_enum_cls = super().__new__(cls, *args, **kw)  # type: ignore
        # Only check abstractions if members were defined.
        if abstract_enum_cls._member_map_:
            try:  # Handle existence of undefined abstract methods.
                absmethods = list(abstract_enum_cls.__abstractmethods__)
                if absmethods:
                    missing = ', '.join(f'{method!r}' for method in absmethods)
                    plural = 's' if len(absmethods) > 1 else ''
                    raise TypeError(
                        f'cannot instantiate abstract class {abstract_enum_cls.__name__!r}'
                        f' with abstract method{plural} {missing}')
            except AttributeError:
                pass
            if hasattr(abstract_enum_cls, '_init_serialization_cache'):
                abstract_enum_cls._init_serialization_cache()
        return abstract_enum_cls


E = TypeVar('E', bound=Enum)


class SerializableEnumMixin(Enum, metaclass=ABCEnumMeta):
    """Base interface for serializable Enum Mixins which go in/out to the API"""

    @abstractmethod
    def __str__(self) -> str:
        """string constructor"""

    @abstractmethod
    def serialize(self) -> str:
        """The method to serialize this enum for api consumption"""

    @classmethod
    @abstractmethod
    def deserialize(cls: type[E], value: str) -> E:
        """The method to deserialize a string to an enum object"""


S = TypeVar('S', bound=SerializableEnumMixin)


class DBEnumMixIn(SerializableEnumMixin, metaclass=ABCEnumMeta):
    """Base interface for a serializable enum that also gets saved to and read from the DB"""

    @abstractmethod
    def serialize_for_db(self) -> str:
        """Method to serialize enum for saving in the DB"""

    @classmethod
    @abstractmethod
    def deserialize_from_db(cls: type[S], value: Any) -> S:
        """Method to deserialize a DB value and create an object of this enum.

        -May raise a DeserializationError if something is wrong with the DB data"""


class SerializableEnumNameMixin(SerializableEnumMixin):
    """An enum that uses the name of the enum to serialize/deserialize"""

    _serialized_name: str
    _deserialize_map: ClassVar[dict[str, Any]]

    @classmethod
    def _init_serialization_cache(cls) -> None:
        deserialize_map: dict[str, Any] = {}
        for member in cls:
            member._serialized_name = member.name.lower().replace('_', ' ')
        for name, member in cls.__members__.items():
            if name == name.upper():
                serialized = name.lower().replace('_', ' ')
                deserialize_map[serialized] = member
                deserialize_map[name] = member
                if '_' in name:
                    deserialize_map[name.lower()] = member
        cls._deserialize_map = deserialize_map

    def __str__(self) -> str:
        return self._serialized_name

    def serialize(self) -> str:
        return self._serialized_name

    @classmethod
    def deserialize(cls, value: str) -> Self:
        """May raise DeserializationError if the given value can't be deserialized"""
        if type(value) is str:
            if (member := cls._deserialize_map.get(value)) is not None:
                return member
        elif not isinstance(value, str):
            raise DeserializationError(
                f'Failed to deserialize {cls.__name__} value from non string value: {value}',
            )

        if (member := cls._member_map_.get(value.replace(' ', '_').upper())) is not None:
            return member  # type: ignore[return-value]

        raise DeserializationError(f'Failed to deserialize {cls.__name__} value {value}')


class SerializableEnumValueMixin(SerializableEnumMixin):
    """An enum that uses lowercase value for serialization but uses name for __str__"""

    _serialized_name: str
    _serialized_value: str
    _deserialize_map: ClassVar[dict[str, Any]]

    @classmethod
    def _init_serialization_cache(cls) -> None:
        deserialize_map: dict[str, Any] = {}
        for member in cls:
            member._serialized_name = member.name.lower().replace('_', ' ')
            if isinstance(member.value, str):
                serialized_value = member.value.lower().replace('_', ' ')
                member._serialized_value = serialized_value
                if member.value == member.value.upper():
                    deserialize_map[serialized_value] = member
                    deserialize_map[member.value] = member
                    if '_' in member.value:
                        deserialize_map[member.value.lower()] = member
        cls._deserialize_map = deserialize_map

    def __str__(self) -> str:
        return self._serialized_name

    def serialize(self) -> str:
        return self._serialized_value

    @classmethod
    def deserialize(cls, value: str) -> Self:
        """May raise DeserializationError if the given value can't be deserialized"""
        if type(value) is str:
            if (member := cls._deserialize_map.get(value)) is not None:
                return member
        elif not isinstance(value, str):
            raise DeserializationError(
                f'Failed to deserialize {cls.__name__} value from non string value: {value}',
            )

        upper_value = value.replace(' ', '_').upper()
        try:
            return cls(upper_value)
        except ValueError as e:
            raise DeserializationError(f'Failed to deserialize {cls.__name__} value {value}') from e  # noqa: E501


class SerializableEnumIntValueMixin(SerializableEnumMixin):
    """An enum that uses name for serialization to/from api but has an int value.
    For serialization to/from DB the int value is used"""

    _serialized_name: str
    _serialized_value: str

    @classmethod
    def _init_serialization_cache(cls) -> None:
        for member in cls:
            member._serialized_name = member.name.lower().replace('_', ' ')
            if isinstance(member.value, str):
                member._serialized_value = member.value.lower().replace('_', ' ')

    def __str__(self) -> str:
        return self._serialized_name

    def serialize(self) -> str:
        return self._serialized_value

    @classmethod
    def deserialize(cls, value: str) -> Self:
        """May raise DeserializationError if the given value can't be deserialized"""
        if not isinstance(value, str):
            raise DeserializationError(
                f'Failed to deserialize {cls.__name__} value from non string value: {value}',
            )

        upper_value = value.replace(' ', '_').upper()
        try:
            return cls(upper_value)
        except ValueError as e:
            raise DeserializationError(f'Failed to deserialize {cls.__name__} value {value}') from e  # noqa: E501


class DBCharEnumMixIn(SerializableEnumNameMixin, DBEnumMixIn):
    """A serializable enum with an int value that also goes into
    the DB and gets saved as an ASCII character"""

    _db_char: str
    _db_char_map: ClassVar[dict[str, Any]]

    @classmethod
    def _init_serialization_cache(cls) -> None:
        super()._init_serialization_cache()
        db_char_map: dict[str, Any] = {}
        for member in cls:
            if isinstance(member.value, int):
                char = chr(member.value + 64)
                member._db_char = char
                if member.value >= 1:
                    db_char_map[char] = member
        cls._db_char_map = db_char_map

    def serialize_for_db(self) -> str:
        return self._db_char

    @classmethod
    def deserialize_from_db(cls, value: str) -> Self:
        """May raise a DeserializationError if something is wrong with the DB data"""
        if type(value) is str:
            if (member := cls._db_char_map.get(value)) is not None:
                return member
        elif not isinstance(value, str):
            raise DeserializationError(
                f'Failed to deserialize {cls.__name__} DB value from non string value: {value}',
            )
        else:
            try:
                number = ord(value)
            except TypeError as e:
                raise DeserializationError(
                    f'Failed to deserialize {cls.__name__} DB value from multi-character value: {value}',  # noqa: E501
                ) from e

            if number >= 65 and (member := cls._value2member_map_.get(number - 64)) is not None:
                return member  # type: ignore[return-value]
            raise DeserializationError(f'Failed to deserialize {cls.__name__} DB value {value}')

        if len(value) != 1:
            raise DeserializationError(
                f'Failed to deserialize {cls.__name__} DB value from multi-character value: {value}',  # noqa: E501
            )

        raise DeserializationError(f'Failed to deserialize {cls.__name__} DB value {value}')


class DBIntEnumMixIn(SerializableEnumNameMixin, DBEnumMixIn):
    """A serializable enum with an int value that also goes into
    the DB and gets saved as an int there but gets serialized/to from API as a string"""

    def serialize_for_db(self) -> int:  # type: ignore[override]  # changed return on purpose
        return self.value

    @classmethod
    def deserialize_from_db(cls, value: int) -> Self:
        """May raise a DeserializationError if something is wrong with the DB data"""
        if type(value) is int and (member := cls._value2member_map_.get(value)) is not None:
            return member  # type: ignore[return-value]
        try:
            return cls(value)
        except ValueError as e:
            raise DeserializationError(f'Could not deserialize {cls.__name__} from value {value}') from e  # noqa: E501
