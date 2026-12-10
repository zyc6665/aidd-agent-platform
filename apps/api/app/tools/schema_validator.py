# apps/api/app/tools/schema_validator.py
"""工具参数Schema验证器

根据详细设计说明书 3.3 节实现。
负责验证工具输入参数和生成前端表单配置。
"""

from typing import Any, Dict, Iterator, List, Optional
import logging
from urllib.parse import unquote

try:
    from jsonschema import Draft7Validator
    HAS_JSONSCHEMA = True
except ImportError:
    HAS_JSONSCHEMA = False

try:
    # jsonschema 4.18+ resolves ``$ref`` through ``referencing``.  With an empty
    # registry and no ``retrieve`` callback, any non-local reference fails fast
    # instead of attempting a network fetch at validation time.
    from referencing import Registry
    from referencing.exceptions import Unresolvable
    HAS_REFERENCING = True
except ImportError:  # pragma: no cover - requirements pin jsonschema 4.25.1
    HAS_REFERENCING = False

logger = logging.getLogger(__name__)


#: Schema keywords whose value is a map of subschemas.
_SCHEMA_MAP_KEYWORDS = ("properties", "patternProperties", "definitions", "$defs")
#: Schema keywords whose value is a single subschema.
_SCHEMA_SINGLE_KEYWORDS = (
    "additionalProperties",
    "additionalItems",
    "contains",
    "propertyNames",
    "not",
    "if",
    "then",
    "else",
)
#: Schema keywords whose value is a list of subschemas.
_SCHEMA_LIST_KEYWORDS = ("allOf", "anyOf", "oneOf")


def _iter_schema_objects(node: Any) -> Iterator[Dict[str, Any]]:
    """Yield every subschema object, visiting schema positions only.

    ``default``/``const``/``enum``/``examples`` hold instance values, not
    schemas: recursing into them mistakes data such as ``{"$ref": "literal"}``
    for a real reference.
    """
    if not isinstance(node, dict):
        return
    yield node
    for key, value in node.items():
        if key in _SCHEMA_MAP_KEYWORDS:
            if isinstance(value, dict):
                for subschema in value.values():
                    yield from _iter_schema_objects(subschema)
        elif key in _SCHEMA_SINGLE_KEYWORDS:
            yield from _iter_schema_objects(value)
        elif key == "items":
            if isinstance(value, list):
                for subschema in value:
                    yield from _iter_schema_objects(subschema)
            else:
                yield from _iter_schema_objects(value)
        elif key == "dependencies":
            if isinstance(value, dict):
                for subschema in value.values():
                    if isinstance(subschema, dict):
                        yield from _iter_schema_objects(subschema)
        elif key in _SCHEMA_LIST_KEYWORDS:
            if isinstance(value, list):
                for subschema in value:
                    yield from _iter_schema_objects(subschema)


def _iter_schema_refs(node: Any) -> Iterator[str]:
    """Yield every ``$ref`` string declared in a schema position."""
    for subschema in _iter_schema_objects(node):
        ref = subschema.get("$ref")
        if isinstance(ref, str):
            yield ref


def _resolve_local_ref(schema: Dict[str, Any], ref: str) -> Any:
    """Resolve a local ``#/...`` JSON Pointer against ``schema``.

    A URI fragment percent-encodes the JSON Pointer, so the runtime decodes the
    whole fragment before splitting on ``/``.  Registration must use the same
    order, or a reference can register but fail at run time: ``#/definitions/x%2Fy``
    addresses the nested ``x`` → ``y`` path, while a definition literally named
    ``x/y`` must be written ``#/definitions/x~1y``.  ``%20`` and the RFC 6901
    ``~1``/``~0`` escapes inside a token resolve as before.
    """
    pointer = unquote(ref[1:])
    if not pointer:
        return schema
    if not pointer.startswith("/"):
        raise ValueError(f"unsupported local reference {ref!r}")
    node: Any = schema
    for raw_token in pointer[1:].split("/"):
        token = raw_token.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict):
            node = node[token]
        elif isinstance(node, list):
            node = node[int(token)]
        else:
            raise KeyError(token)
    return node


#: Keywords whose subschema validates the same instance the parent validates.
#: A reference cycle that only passes through these never consumes input and
#: makes the Draft-07 validator recurse until ``RecursionError``.
_NO_PROGRESS_SINGLE_KEYWORDS = ("not", "if", "then", "else")
_NO_PROGRESS_LIST_KEYWORDS = ("allOf", "anyOf", "oneOf")


def _iter_no_progress_subschemas(schema: Dict[str, Any]) -> Iterator[Any]:
    """Yield subschemas evaluated against the same instance as ``schema``.

    ``properties``/``items``/``additionalProperties`` descend into the instance,
    so recursive definitions built on them terminate for finite data and are
    legitimate.  Only the keywords below can close a zero-progress loop.
    """
    for keyword in _NO_PROGRESS_LIST_KEYWORDS:
        branches = schema.get(keyword)
        if isinstance(branches, list):
            for branch in branches:
                yield branch
    for keyword in _NO_PROGRESS_SINGLE_KEYWORDS:
        yield schema.get(keyword)
    dependencies = schema.get("dependencies")
    if isinstance(dependencies, dict):
        for subschema in dependencies.values():
            if isinstance(subschema, dict):
                yield subschema


def _resolve_ref_chain(
    schema: Dict[str, Any],
    ref: str,
    field_name: str,
    *,
    schema_object_ids: set[int],
) -> None:
    """Follow a local ``$ref`` and reject what cannot validate at run time.

    - a target that is not a schema object (e.g. ``#/type``) crashes validation
      with ``AttributeError``;
    - a target inside instance data (e.g. ``#/default/x``) can be a plain dict,
      so registration used to accept it and run time raised ``TypeError``;
    - a chain that loops back on itself (A → B → A, directly or through
      ``allOf``/``anyOf``/``oneOf``/``not``/``if``/``then``/``else``)
      never terminates;
    - references nested under a relative ``$id`` are resolved against that
      ``$id`` at run time, not against the document root used here.
    """
    _assert_no_reference_cycle(
        schema,
        ref,
        field_name,
        schema_object_ids=schema_object_ids,
        open_refs=set(),
        open_objects=set(),
    )


def _assert_no_reference_cycle(
    schema: Dict[str, Any],
    ref: str,
    field_name: str,
    *,
    schema_object_ids: set[int],
    open_refs: set[str],
    open_objects: set[int],
) -> None:
    if ref in open_refs:
        raise ValueError(
            f"{field_name} contains a circular local reference chain at "
            f"{ref!r}"
        )
    open_refs.add(ref)
    try:
        try:
            target = _resolve_local_ref(schema, ref)
        except (KeyError, ValueError, IndexError) as exc:
            raise ValueError(
                f"{field_name} contains an unresolvable local reference: {ref!r}"
            ) from exc
        if isinstance(target, bool):
            # Draft-07 boolean schemas (``true``/``false``) are valid reference
            # targets and validate without recursion.
            return
        if not isinstance(target, dict):
            raise ValueError(
                f"{field_name} local reference {ref!r} must point to a "
                "schema object"
            )
        if id(target) not in schema_object_ids:
            raise ValueError(
                f"{field_name} local reference {ref!r} must point to a schema "
                "definition, not to a value such as a 'default'"
            )
        _walk_no_progress(
            schema,
            target,
            field_name,
            schema_object_ids=schema_object_ids,
            open_refs=open_refs,
            open_objects=open_objects,
        )
    finally:
        open_refs.discard(ref)


def _walk_no_progress(
    schema: Dict[str, Any],
    target: Dict[str, Any],
    field_name: str,
    *,
    schema_object_ids: set[int],
    open_refs: set[str],
    open_objects: set[int],
) -> None:
    target_id = id(target)
    if target_id in open_objects:
        raise ValueError(
            f"{field_name} contains a circular local reference chain that "
            "never descends into the instance"
        )
    open_objects.add(target_id)
    try:
        inner_ref = target.get("$ref")
        if isinstance(inner_ref, str) and inner_ref.startswith("#") and inner_ref != "#":
            _assert_no_reference_cycle(
                schema,
                inner_ref,
                field_name,
                schema_object_ids=schema_object_ids,
                open_refs=open_refs,
                open_objects=open_objects,
            )
        for subschema in _iter_no_progress_subschemas(target):
            if isinstance(subschema, dict):
                _walk_no_progress(
                    schema,
                    subschema,
                    field_name,
                    schema_object_ids=schema_object_ids,
                    open_refs=open_refs,
                    open_objects=open_objects,
                )
    finally:
        open_objects.discard(target_id)


def _check_schema_refs(schema: Dict[str, Any], field_name: str) -> None:
    """Reject references the offline runtime cannot resolve.

    A schema is stored and later validated inside an offline deployment, so an
    external ``$ref`` would either trigger an outbound request or fail at run
    time.  Both cases must be rejected when the schema is registered.
    """
    schema_object_ids = {id(subschema) for subschema in _iter_schema_objects(schema)}
    for subschema in _iter_schema_objects(schema):
        if "$id" in subschema:
            raise ValueError(
                f"{field_name} must not declare '$id': local references are "
                "resolved against the document root, and a nested '$id' would "
                "change the base URI when the schema is validated"
            )
    for ref in _iter_schema_refs(schema):
        if not ref.startswith("#"):
            raise ValueError(
                f"{field_name} must not reference external schemas: {ref!r} "
                "(only local '#/...' references are supported)"
            )
        if ref == "#":
            raise ValueError(
                f"{field_name} must not reference the whole document with '#': "
                "it makes validation recurse without progress"
            )
        _resolve_ref_chain(
            schema,
            ref,
            field_name,
            schema_object_ids=schema_object_ids,
        )


def validate_json_schema_definition(
    schema: Dict[str, Any],
    field_name: str = "JSON Schema",
) -> Dict[str, Any]:
    """Validate a JSON Schema definition with the supported Draft-07 validator."""
    if not isinstance(schema, dict):
        raise ValueError(f"{field_name} must be a JSON object")

    _check_schema_refs(schema, field_name)

    if HAS_JSONSCHEMA:
        try:
            Draft7Validator.check_schema(schema)
        except Exception as exc:
            raise ValueError(f"{field_name} must be valid JSON Schema Draft-07: {exc}") from exc

    return schema


class SchemaValidationError(Exception):
    """Schema验证错误"""

    def __init__(
        self,
        message: str,
        field: Optional[str] = None,
        schema_path: Optional[str] = None,
        value: Any = None
    ):
        self.message = message
        self.field = field
        self.schema_path = schema_path
        self.value = value
        super().__init__(message)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "message": self.message,
            "field": self.field,
            "schema_path": self.schema_path,
            "value": self.value
        }


class ToolSchemaValidator:
    """工具参数Schema验证器

    负责：
    1. 验证输入参数是否符合Schema
    2. 根据Schema生成前端表单配置
    3. 提取参数的默认值
    """

    # 支持的JSON Schema类型到前端组件的映射
    TYPE_WIDGET_MAP = {
        "string": "input",
        "number": "number",
        "integer": "number",
        "boolean": "checkbox",
        "array": "array",
        "object": "object",
    }

    # 支持的格式到前端组件的映射
    FORMAT_WIDGET_MAP = {
        "email": "email",
        "uri": "url",
        "date": "date",
        "date-time": "datetime",
        "time": "time",
        "password": "password",
        "textarea": "textarea",
        "file": "file",
    }

    @classmethod
    def validate_input_params(
        cls,
        params: Dict[str, Any],
        schema: Dict[str, Any],
        raise_exception: bool = True
    ) -> List[SchemaValidationError]:
        """验证输入参数

        Args:
            params: 输入参数字典
            schema: JSON Schema定义
            raise_exception: 是否在验证失败时抛出异常

        Returns:
            List[SchemaValidationError]: 验证错误列表

        Raises:
            SchemaValidationError: 当raise_exception=True且验证失败时
        """
        if not HAS_JSONSCHEMA:
            # 如果没有jsonschema库，执行基本验证
            errors = cls._basic_validation(params, schema)
        else:
            try:
                errors = cls._collect_errors(params, schema)
            except Exception as exc:
                # An unresolvable ``$ref`` must surface as a validation error,
                # not as an attempt to fetch the referenced document.
                if HAS_REFERENCING and isinstance(exc, Unresolvable):
                    raise SchemaValidationError(
                        message=(
                            "schema reference cannot be resolved offline: "
                            f"{exc}"
                        ),
                        schema_path="$ref",
                    ) from exc
                # Schemas stored before registration-time checks existed may
                # still contain a non-schema reference target (AttributeError),
                # a non-schema keyword value such as ``{"type": 123}``
                # (TypeError), or a reference cycle (RecursionError).  Fail
                # closed with a 422-shaped error instead of crashing the request
                # with 500.
                if isinstance(exc, (AttributeError, TypeError, RecursionError)):
                    raise SchemaValidationError(
                        message=(
                            "schema cannot be validated offline: "
                            f"{type(exc).__name__}: {exc}"
                        ),
                        schema_path="$ref",
                    ) from exc
                raise

        if errors and raise_exception:
            raise errors[0]

        return errors

    @staticmethod
    def _offline_validator(schema: Dict[str, Any]) -> "Draft7Validator":
        """Build a validator that never resolves references over the network."""
        return _offline_draft7_validator(schema)

    @classmethod
    def _collect_errors(
        cls,
        params: Dict[str, Any],
        schema: Dict[str, Any],
    ) -> List[SchemaValidationError]:
        """Collect every validation error in the schema's natural order."""
        validator = cls._offline_validator(schema)
        return [
            SchemaValidationError(
                message=err.message,
                field=".".join(str(p) for p in err.path) if err.path else None,
                schema_path=(
                    ".".join(str(p) for p in err.schema_path)
                    if err.schema_path
                    else None
                ),
                value=err.instance,
            )
            for err in validator.iter_errors(params)
        ]

    @classmethod
    def _basic_validation(
        cls,
        params: Dict[str, Any],
        schema: Dict[str, Any]
    ) -> List[SchemaValidationError]:
        """基本验证（不使用jsonschema库）"""
        errors = []
        properties = schema.get("properties", {})
        required = schema.get("required", [])

        # 检查必填字段
        for field_name in required:
            if field_name not in params or params[field_name] is None:
                errors.append(SchemaValidationError(
                    message=f"'{field_name}' is a required property",
                    field=field_name
                ))

        # 检查类型
        for field_name, value in params.items():
            if field_name not in properties:
                continue

            field_schema = properties[field_name]
            expected_type = field_schema.get("type")

            if expected_type and not cls._check_type(value, expected_type):
                errors.append(SchemaValidationError(
                    message=f"'{field_name}' has invalid type, expected {expected_type}",
                    field=field_name,
                    value=value
                ))

        return errors

    @staticmethod
    def _check_type(value: Any, expected_type: str) -> bool:
        """检查值类型"""
        if value is None:
            return True  # None值的验证由required处理

        type_map = {
            "string": str,
            "number": (int, float),
            "integer": int,
            "boolean": bool,
            "array": list,
            "object": dict,
        }

        expected = type_map.get(expected_type)
        if expected:
            return isinstance(value, expected)
        return True

    @classmethod
    def generate_form_config(
        cls,
        schema: Dict[str, Any],
        include_advanced: bool = True
    ) -> List[Dict[str, Any]]:
        """根据Schema生成前端表单配置

        Args:
            schema: JSON Schema定义
            include_advanced: 是否包含高级配置项

        Returns:
            List[Dict[str, Any]]: 表单字段配置列表
        """
        form_fields = []
        properties = schema.get("properties", {})
        required = schema.get("required", [])

        for field_name, field_schema in properties.items():
            # 跳过隐藏字段
            if field_schema.get("hidden", False) and not include_advanced:
                continue

            field_config = cls._generate_field_config(
                field_name,
                field_schema,
                field_name in required
            )
            form_fields.append(field_config)

        # 按照order属性排序
        form_fields.sort(key=lambda x: x.get("order", 999))

        return form_fields

    @classmethod
    def _generate_field_config(
        cls,
        field_name: str,
        field_schema: Dict[str, Any],
        is_required: bool
    ) -> Dict[str, Any]:
        """生成单个字段配置"""
        field_type = field_schema.get("type", "string")
        # 基础配置
        field_config = {
            "name": field_name,
            "label": field_schema.get("title", cls._to_label(field_name)),
            "description": field_schema.get("description", ""),
            "required": is_required,
            "type": field_type,
            "order": field_schema.get("order", 999),
        }

        # 确定组件类型
        widget = cls._determine_widget(field_schema)
        field_config["widget"] = widget

        # 处理字符串类型
        if field_type == "string":
            cls._handle_string_field(field_config, field_schema)

        # 处理数字类型
        elif field_type in ("number", "integer"):
            cls._handle_number_field(field_config, field_schema)

        # 处理布尔类型
        elif field_type == "boolean":
            field_config["widget"] = "switch"

        # 处理数组类型
        elif field_type == "array":
            cls._handle_array_field(field_config, field_schema)

        # 处理对象类型
        elif field_type == "object":
            cls._handle_object_field(field_config, field_schema)

        # 默认值
        if "default" in field_schema:
            field_config["default"] = field_schema["default"]

        # 示例值
        if "examples" in field_schema:
            field_config["examples"] = field_schema["examples"]

        # 占位符
        if "placeholder" in field_schema:
            field_config["placeholder"] = field_schema["placeholder"]

        # 只读
        if field_schema.get("readOnly"):
            field_config["readOnly"] = True

        # 禁用
        if field_schema.get("disabled"):
            field_config["disabled"] = True

        # 提示
        if "hint" in field_schema:
            field_config["hint"] = field_schema["hint"]

        return field_config

    @classmethod
    def _determine_widget(cls, field_schema: Dict[str, Any]) -> str:
        """确定组件类型"""
        # 优先使用显式指定的widget
        if "widget" in field_schema:
            return field_schema["widget"]

        field_type = field_schema.get("type", "string")
        field_format = field_schema.get("format")

        # 根据format确定
        if field_format and field_format in cls.FORMAT_WIDGET_MAP:
            return cls.FORMAT_WIDGET_MAP[field_format]

        # 枚举类型
        if "enum" in field_schema:
            enum_count = len(field_schema["enum"])
            if enum_count <= 3:
                return "radio"
            return "select"

        # 根据type确定
        return cls.TYPE_WIDGET_MAP.get(field_type, "input")

    @classmethod
    def _handle_string_field(
        cls,
        field_config: Dict[str, Any],
        field_schema: Dict[str, Any]
    ) -> None:
        """处理字符串类型字段"""
        # 枚举选项
        if "enum" in field_schema:
            field_config["options"] = [
                {"label": opt, "value": opt}
                for opt in field_schema["enum"]
            ]

        # 长度限制
        if "minLength" in field_schema:
            field_config["minLength"] = field_schema["minLength"]
        if "maxLength" in field_schema:
            field_config["maxLength"] = field_schema["maxLength"]

        # 正则模式
        if "pattern" in field_schema:
            field_config["pattern"] = field_schema["pattern"]

        # 多行文本
        if field_schema.get("format") == "textarea" or field_schema.get("maxLength", 0) > 200:
            field_config["widget"] = "textarea"
            field_config["rows"] = field_schema.get("rows", 4)

    @classmethod
    def _handle_number_field(
        cls,
        field_config: Dict[str, Any],
        field_schema: Dict[str, Any]
    ) -> None:
        """处理数字类型字段"""
        if "minimum" in field_schema:
            field_config["min"] = field_schema["minimum"]
        if "maximum" in field_schema:
            field_config["max"] = field_schema["maximum"]
        if "multipleOf" in field_schema:
            field_config["step"] = field_schema["multipleOf"]
        else:
            field_config["step"] = 1 if field_schema.get("type") == "integer" else 0.1

        # 滑块组件
        if "slider" in field_schema.get("widget", ""):
            field_config["widget"] = "slider"

    @classmethod
    def _handle_array_field(
        cls,
        field_config: Dict[str, Any],
        field_schema: Dict[str, Any]
    ) -> None:
        """处理数组类型字段"""
        items = field_schema.get("items", {})
        field_config["items"] = items

        if "minItems" in field_schema:
            field_config["minItems"] = field_schema["minItems"]
        if "maxItems" in field_schema:
            field_config["maxItems"] = field_schema["maxItems"]

        # 标签选择器
        if items.get("type") == "string" and "enum" in items:
            field_config["widget"] = "tags"
            field_config["options"] = items["enum"]

    @classmethod
    def _handle_object_field(
        cls,
        field_config: Dict[str, Any],
        field_schema: Dict[str, Any]
    ) -> None:
        """处理对象类型字段"""
        properties = field_schema.get("properties", {})
        required = field_schema.get("required", [])

        # 递归生成子字段配置
        sub_fields = []
        for sub_name, sub_schema in properties.items():
            sub_config = cls._generate_field_config(
                sub_name, sub_schema, sub_name in required
            )
            sub_fields.append(sub_config)

        field_config["properties"] = sub_fields

    @staticmethod
    def _to_label(field_name: str) -> str:
        """将字段名转换为标签"""
        # snake_case -> Title Case
        return field_name.replace("_", " ").replace("-", " ").title()

    @classmethod
    def extract_defaults(cls, schema: Dict[str, Any]) -> Dict[str, Any]:
        """从Schema中提取默认值

        Args:
            schema: JSON Schema定义

        Returns:
            Dict[str, Any]: 默认值字典
        """
        defaults = {}
        properties = schema.get("properties", {})

        for field_name, field_schema in properties.items():
            if "default" in field_schema:
                defaults[field_name] = field_schema["default"]
            elif field_schema.get("type") == "object":
                # 递归提取嵌套对象的默认值
                nested_defaults = cls.extract_defaults(field_schema)
                if nested_defaults:
                    defaults[field_name] = nested_defaults

        return defaults

    @classmethod
    def merge_with_defaults(
        cls,
        params: Dict[str, Any],
        schema: Dict[str, Any]
    ) -> Dict[str, Any]:
        """将参数与默认值合并

        Args:
            params: 用户输入参数
            schema: JSON Schema定义

        Returns:
            Dict[str, Any]: 合并后的参数
        """
        defaults = cls.extract_defaults(schema)

        # 深度合并
        result = defaults.copy()
        for key, value in params.items():
            if isinstance(value, dict) and isinstance(result.get(key), dict):
                result[key] = {**result[key], **value}
            else:
                result[key] = value

        return result


def _offline_draft7_validator(schema: Dict[str, Any]) -> "Draft7Validator":
    """Build a Draft-07 validator that never resolves references over the network."""
    if HAS_REFERENCING:
        return Draft7Validator(schema, registry=Registry())
    return Draft7Validator(schema)


def resolve_local_schema_ref(schema: Dict[str, Any], ref: str) -> Any:
    """Resolve a local ``#/...`` reference that already passed registration.

    Schema walkers (platform-key detection, null handling) must follow the same
    pointer semantics as the runtime validator; keeping the decoding in one
    place is what prevents registration and run time from disagreeing.
    """
    return _resolve_local_ref(schema, ref)


def _static_schema_allows_null(
    schema: Any,
    *,
    root: Dict[str, Any] | None = None,
    visited: set[str] | None = None,
) -> bool:
    """Fallback for installations without ``jsonschema`` (never used in CI)."""
    if isinstance(schema, bool):
        # ``true`` accepts every instance (null included), ``false`` none.
        return schema
    if not isinstance(schema, dict):
        return False
    if root is None:
        root = schema
    if visited is None:
        visited = set()
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#") and ref != "#":
        if ref in visited:
            return False
        visited.add(ref)
        try:
            target = _resolve_local_ref(root, ref)
        except Exception:
            return False
        return _static_schema_allows_null(target, root=root, visited=visited)
    schema_type = schema.get("type")
    if schema_type == "null":
        return True
    if isinstance(schema_type, list) and "null" in schema_type:
        return True
    if "const" in schema and schema.get("const") is None:
        return True
    enum = schema.get("enum")
    if isinstance(enum, list) and any(item is None for item in enum):
        return True
    any_of = schema.get("anyOf")
    if isinstance(any_of, list) and any(
        _static_schema_allows_null(branch, root=root, visited=set(visited))
        for branch in any_of
    ):
        return True
    one_of = schema.get("oneOf")
    if isinstance(one_of, list) and sum(
        _static_schema_allows_null(branch, root=root, visited=set(visited))
        for branch in one_of
    ) == 1:
        return True
    all_of = schema.get("allOf")
    if isinstance(all_of, list) and all_of and all(
        _static_schema_allows_null(branch, root=root, visited=set(visited))
        for branch in all_of
    ):
        return True
    if not schema_type and not any(
        keyword in schema
        for keyword in ("const", "enum", "anyOf", "oneOf", "allOf", "$ref")
    ):
        # No type constraint: JSON Schema accepts any instance, null included.
        return True
    return False


def schema_accepts_null(schema: Any, *, root: Dict[str, Any] | None = None) -> bool:
    """Return whether ``null`` is a valid instance for ``schema``.

    Uses the same offline Draft-07 validator that enforces the schema at task
    creation, so ``$ref``, ``oneOf`` exclusivity, and ``allOf`` intersections
    agree with run-time validation instead of being approximated statically.

    ``root`` is the document the schema belongs to.  A field schema carrying a
    local ``$ref`` can only be resolved against that root; building a validator
    from the field alone would raise ``Unresolvable`` and wrongly report that
    an optional null is rejected.
    """
    if isinstance(schema, bool):
        # Draft-07 boolean schemas: ``true`` accepts every instance (null
        # included), ``false`` accepts none.  Without this, an inline
        # ``properties.x: true`` dropped an explicit ``x=null`` while the same
        # schema reached through ``$ref`` kept it.
        return schema
    if not isinstance(schema, dict):
        return False
    if not HAS_JSONSCHEMA:
        return _static_schema_allows_null(schema, root=root)
    try:
        if root is not None and root is not schema:
            validator = _offline_draft7_validator(root).evolve(schema=schema)
        else:
            validator = _offline_draft7_validator(schema)
        return bool(validator.is_valid(None))
    except Exception:
        # An unreadable schema cannot be trusted; fall back to the static walk
        # (which still follows local ``$ref``).  The main validation pass
        # reports the defect if the schema is genuinely broken.
        return _static_schema_allows_null(schema, root=root)
