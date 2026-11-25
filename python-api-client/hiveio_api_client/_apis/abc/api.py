# APIs call the protected interface of their owner (handle implementing Sendable) - by design.
from __future__ import annotations

import json
import re
from abc import ABC
from collections import defaultdict
from enum import IntEnum
from functools import wraps
from typing import (
    TYPE_CHECKING,
    ClassVar,
    Concatenate,
    Generic,
    ParamSpec,
    TypeVar,
    cast,
    get_type_hints,
)

from hiveio_api_client._apis.abc.endpoint import Endpoint
from hiveio_api_client._apis.abc.rest_api_definition_helpers import (
    AsyncRestApiDefinitionHelper,
    SyncRestApiDefinitionHelper,
)
from hiveio_api_client._apis.abc.sendable import AsyncSendable, SyncSendable
from hiveio_api_client._apis.abc.validation_masks import compiled_validation_masks
from hiveio_api_client._communication.abc.communicator_models import AsyncCallbacks, Callbacks
from hiveio_api_client._communication.url import HttpUrl
from hiveio_api_client._utilities.build_json_rpc_call import build_json_rpc_call
from hiveio_api_client._values import json_default, to_api_builtins

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from hiveio_api_client._apis.abc.api_collection import AbstractAsyncApiCollection, AbstractSyncApiCollection
    from hiveio_api_client._communication.abc.communicator_models import Methods
    from hiveio_api_client._communication.jsonrpc import ExpectResultT

P = ParamSpec("P")
R = TypeVar("R")
HandleT = TypeVar("HandleT", bound=SyncSendable | AsyncSendable)
SyncApiT = TypeVar("SyncApiT", bound="AbstractSyncApi")
AsyncApiT = TypeVar("AsyncApiT", bound="AbstractAsyncApi")

RegisteredApisT = defaultdict[bool, defaultdict[str, set[str]]]
ApiArgumentsToSerialize = tuple[tuple[object, ...], dict[str, object]]


class ApiArgumentSerialization(IntEnum):
    """
    How arguments of endpoints are sent as `params` of JSON-RPC calls.

    - `OBJECT` - keyword arguments as an object (`{"account": "alice"}`),
    - `ARRAY` - positional arguments as an array (`["alice"]`, e.g. condenser_api),
    - `DOUBLE_ARRAY` - positional arguments as an array in an array (`[["alice"]]`).
    """

    OBJECT = 0
    ARRAY = 1
    DOUBLE_ARRAY = 2


def _convert_pascal_case_to_sneak_case(pascal_case_input: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", pascal_case_input).lower()


def copy_validation_masks(source: object, target: object) -> None:
    """
    Give the APIs of `target` the validation masks of the APIs of `source` (`BoundEndpoint.set_validation_mask`).

    E.g. the APIs of a batch get the masks of the APIs of its handle - the batch has APIs of its own. `source` and
    `target` are APIs or collections of APIs (their APIs are matched by names of attributes); the masks are compiled
    by the APIs of `target`.
    """
    if isinstance(source, AbstractApi) and isinstance(target, AbstractApi):
        source._copy_validation_masks_to(target)
        return
    for name, source_api in getattr(source, "__dict__", {}).items():
        target_api = getattr(target, name, None)
        if isinstance(source_api, AbstractApi) and isinstance(target_api, AbstractApi):
            source_api._copy_validation_masks_to(target_api)


class _ApiCallbacks[CallbacksT: (Callbacks, AsyncCallbacks)]:
    """Callbacks of an API (`root`) and of its endpoints, joined with the callbacks of its collection for a request."""

    def __init__(self, callbacks_type: type[CallbacksT]) -> None:
        self.__type: type[CallbacksT] = callbacks_type
        self.root: CallbacksT = callbacks_type()
        self.collection: CallbacksT | None = None
        """Callbacks of the collection the API is an attribute of."""
        self.__endpoints: dict[str, CallbacksT] = {}

    def of_endpoint(self, endpoint_name: str) -> CallbacksT:
        return self.__endpoints.setdefault(endpoint_name, self.__type())

    def of_request(self, endpoint_name: str) -> CallbacksT:
        """Callbacks of a request of the endpoint - of the collection, of the API and of the endpoint, in this order."""
        parts = (self.collection, self.root, self.__endpoints.get(endpoint_name))
        return self.__type.joined(*(part for part in parts if part is not None))


class AbstractApi(ABC, Generic[HandleT]):
    """Base class for apis."""

    __registered_apis: ClassVar[RegisteredApisT] = defaultdict(lambda: defaultdict(set))

    @staticmethod
    def _get_api_name_from_method(method: Callable[..., object]) -> str:
        """Converts __qualname__ to api name."""
        return _convert_pascal_case_to_sneak_case(method.__qualname__.split(".")[0])

    def json_dumps(self) -> Callable[[object], str]:
        """
        Serializer of parameters - converted by `to_api_builtins`, values `json` can not serialize by `json_default`
        of the installed `ValueCodec`.

        `is_testnet` of the owner is given to the codec as a callable - it is asked only when the codec needs it.
        """
        is_testnet = self._owner.is_testnet
        return lambda x: json.dumps(
            to_api_builtins(x, testnet=is_testnet),
            default=json_default,
            separators=(",", ":"),
            ensure_ascii=False,
        )

    def _serialize_params(self, arguments: ApiArgumentsToSerialize) -> str:
        """Return serialized given params. Can be overloaded."""
        json_dumps = self.json_dumps()
        if self.argument_serialization() == ApiArgumentSerialization.ARRAY:
            return json_dumps(arguments[0])
        if self.argument_serialization() == ApiArgumentSerialization.DOUBLE_ARRAY:
            return json_dumps([arguments[0]])
        prepared_kwargs = {}
        for key, value in arguments[1].items():
            prepared_kwargs[key.strip("_")] = value
        return json_dumps(prepared_kwargs)

    def _serialize_single_param(self, param: object) -> str:
        """Return serialized single param. Can be overloaded."""
        return self.json_dumps()(param).strip('"')

    def _verify_positional_keyword_args(self, args: tuple[object, ...], kwargs: dict[str, object]) -> None:
        if self.argument_serialization() == ApiArgumentSerialization.OBJECT:
            if args:
                raise TypeError("This api allows only keyword arguments; Ex.: foo(a=1, b=2, c=3)")
        elif kwargs:
            raise TypeError("This api allows only positional arguments; Ex.: foo(1, 2, 3)")

    @classmethod
    def _register_api(cls) -> bool:
        """Defines is apis should be registered in global collection."""
        return True

    @classmethod
    def _register_method(cls, *, api: str, endpoint: str, sync: bool) -> None:
        """For tests purposes only; Registers apis in global collection."""
        if cls._register_api():
            cls.__registered_apis[sync][api].add(endpoint)

    @classmethod
    def _get_registered_methods(cls) -> RegisteredApisT:
        """Returns registered endpoints."""
        return cls.__registered_apis.copy()

    def _prepare_arguments_for_serialization(self, arguments: ApiArgumentsToSerialize) -> ApiArgumentsToSerialize:
        return arguments

    def argument_serialization(self) -> ApiArgumentSerialization:
        """How arguments of endpoints of the API are sent - keyword arguments as an object by default."""
        return ApiArgumentSerialization.OBJECT

    def base_path(self) -> str:
        """Returns base path for api."""
        return ""

    def prepare_rest_url(
        self,
        positional_args: list[object],
        query_args: dict[str, object],
        api_type_hints: dict[str, object],
        api_orig_path: str,
    ) -> HttpUrl:
        """
        URL of a call of a REST endpoint - its path (after `base_path`) filled with arguments, with query parameters.

        Args:
            positional_args: Arguments of the path, in the order of `api_type_hints`.
            query_args: Arguments sent as query parameters.
            api_type_hints: Type hints of the endpoint - their names (`_` replaced by `-`) are placeholders of the path.
            api_orig_path: Path of the endpoint with placeholders, e.g. `/accounts/{account-name}`.
        """
        # Prepare path in url
        type_hint_names = list(api_type_hints.keys())
        arguments_to_format: dict[str, str] = {}
        for i, arg in enumerate(positional_args):
            arguments_to_format[type_hint_names[i].replace("_", "-")] = self._serialize_single_param(arg)
        path = (self.base_path() + api_orig_path).format(**arguments_to_format)

        return HttpUrl.factory(
            path=path, query={k.replace("_", "-"): self._serialize_single_param(v) for k, v in query_args.items()}
        )

    def __init__(self, owner: HandleT) -> None:
        self._owner = owner
        self.__validation_masks: dict[str, tuple[Mapping[str, object], object]] = {}
        """Validation masks of endpoints - as given and compiled."""

    def _compile_validation_mask(self, endpoint_name: str, mask: Mapping[str, object]) -> object:
        """
        Prepare the validation mask of the endpoint for validators of responses - raise when the mask is wrong.

        APIs with validation models compile it (e.g. to a validation model reduced to the fields of the mask), so a
        wrong mask is reported when it is set and requests do not compile it. By default the mask as it is.
        """
        return mask

    def _set_validation_mask(self, endpoint_name: str, mask: Mapping[str, object] | None) -> None:
        """Set the validation mask of the endpoint (`None` - no mask) - see `BoundEndpoint.set_validation_mask`."""
        if mask is None:
            self.__validation_masks.pop(endpoint_name, None)
        else:
            self.__validation_masks[endpoint_name] = (mask, self._compile_validation_mask(endpoint_name, mask))

    def _validation_mask(self, endpoint_name: str) -> Mapping[str, object] | None:
        """The validation mask of the endpoint, `None` when it has no mask."""
        masks = self.__validation_masks.get(endpoint_name)
        return None if masks is None else masks[0]

    def _compiled_validation_mask(self, endpoint_name: str) -> object | None:
        """The compiled validation mask of the endpoint, `None` when it has no mask."""
        masks = self.__validation_masks.get(endpoint_name)
        return None if masks is None else masks[1]

    def _copy_validation_masks_to(self, target: AbstractApi[HandleT]) -> None:
        """Give the endpoints of the target API the validation masks of the same endpoints of this API."""
        for endpoint_name, (mask, _) in self.__validation_masks.items():
            if hasattr(type(target), endpoint_name):
                target._set_validation_mask(endpoint_name, mask)

    def _compiled_validation_masks_of_request(self, endpoint_name: str) -> Mapping[str, object]:
        """The compiled mask of the endpoint by its JSON-RPC method - for validators of its request."""
        compiled = self._compiled_validation_mask(endpoint_name)
        if compiled is None:
            return {}
        return {f"{self._get_api_name_from_method(getattr(type(self), endpoint_name))}.{endpoint_name}": compiled}


class AbstractSyncApi(AbstractApi[SyncSendable]):
    """Base class for all apis, that provides synchronous endpoints."""

    def __init__(self, owner: SyncSendable) -> None:
        super().__init__(owner)
        self.__callbacks = _ApiCallbacks(Callbacks)

    @property
    def callbacks(self) -> Callbacks:
        """Callbacks of requests of all endpoints of the API - called after callbacks of the API collection."""
        return self.__callbacks.root

    def _endpoint_callbacks(self, endpoint_name: str) -> Callbacks:
        return self.__callbacks.of_endpoint(endpoint_name)

    def _attach_to_collection(self, collection: AbstractSyncApiCollection) -> None:
        self.__callbacks.collection = collection.callbacks

    def _send_request(
        self,
        endpoint_name: str,
        *,
        method: Methods,
        expected_type: type[ExpectResultT],
        data: str | None = None,
        url: HttpUrl | None = None,
    ) -> ExpectResultT:
        """Send the request of the endpoint through the owner, with callbacks of the collection, API and endpoint."""
        callbacks = self.__callbacks.of_request(endpoint_name)
        with compiled_validation_masks(self._compiled_validation_masks_of_request(endpoint_name)):
            return self._owner._send(
                method=method, expected_type=expected_type, data=data, url=url, callbacks=callbacks
            ).result

    def _additional_arguments_actions(
        self,
        endpoint_name: str,
        arguments: ApiArgumentsToSerialize,
    ) -> ApiArgumentsToSerialize:
        return self._prepare_arguments_for_serialization(arguments)

    @classmethod
    def endpoint_jsonrpc(
        cls, wrapped_function: Callable[Concatenate[SyncApiT, P], R]
    ) -> Endpoint[SyncApiT, P, R, Callbacks]:
        """Decorator for all api methods in child classes."""
        wrapped_function_name = wrapped_function.__name__
        api_name = cls._get_api_name_from_method(wrapped_function)
        cls._register_method(api=api_name, endpoint=wrapped_function_name, sync=True)

        @wraps(wrapped_function)
        def impl(this: SyncApiT, /, *args: P.args, **kwargs: P.kwargs) -> R:
            this._verify_positional_keyword_args(args, kwargs)
            endpoint = f"{api_name}.{wrapped_function_name}"
            args_, kwargs_ = this._additional_arguments_actions(endpoint, (args, kwargs))
            data = build_json_rpc_call(
                method=endpoint,
                params=this._serialize_params((args_, kwargs_)),
                id_=this._owner._id_for_jsonrpc_request(),
            )
            return cast(
                "R",
                this._send_request(
                    wrapped_function_name,
                    method="POST",
                    expected_type=get_type_hints(wrapped_function)["return"],
                    data=data,
                ),
            )

        return Endpoint(impl, AbstractSyncApi._endpoint_callbacks)

    @classmethod
    def endpoint_rest(cls) -> type[SyncRestApiDefinitionHelper]:
        """Decorators of REST endpoints of the API (`get`, `post`, ...)."""
        return SyncRestApiDefinitionHelper


class AbstractAsyncApi(AbstractApi[AsyncSendable]):
    """Base class for all apis, that provides asynchronous endpoints."""

    def __init__(self, owner: AsyncSendable) -> None:
        super().__init__(owner)
        self.__callbacks = _ApiCallbacks(AsyncCallbacks)

    @property
    def callbacks(self) -> AsyncCallbacks:
        """Callbacks of requests of all endpoints of the API - called after callbacks of the API collection."""
        return self.__callbacks.root

    def _endpoint_callbacks(self, endpoint_name: str) -> AsyncCallbacks:
        return self.__callbacks.of_endpoint(endpoint_name)

    def _attach_to_collection(self, collection: AbstractAsyncApiCollection) -> None:
        self.__callbacks.collection = collection.callbacks

    async def _async_send_request(
        self,
        endpoint_name: str,
        *,
        method: Methods,
        expected_type: type[ExpectResultT],
        data: str | None = None,
        url: HttpUrl | None = None,
    ) -> ExpectResultT:
        """Send the request of the endpoint through the owner, with callbacks of the collection, API and endpoint."""
        callbacks = self.__callbacks.of_request(endpoint_name)
        with compiled_validation_masks(self._compiled_validation_masks_of_request(endpoint_name)):
            return (
                await self._owner._async_send(
                    method=method, expected_type=expected_type, data=data, url=url, callbacks=callbacks
                )
            ).result

    async def _additional_arguments_actions(
        self,
        endpoint_name: str,
        arguments: ApiArgumentsToSerialize,
    ) -> ApiArgumentsToSerialize:
        return self._prepare_arguments_for_serialization(arguments)

    @classmethod
    def endpoint_jsonrpc(
        cls, wrapped_function: Callable[Concatenate[AsyncApiT, P], Awaitable[R]]
    ) -> Endpoint[AsyncApiT, P, Awaitable[R], AsyncCallbacks]:
        """Decorator for all api methods in child classes."""
        wrapped_function_name = wrapped_function.__name__
        api_name = cls._get_api_name_from_method(wrapped_function)
        cls._register_method(api=api_name, endpoint=wrapped_function_name, sync=False)

        @wraps(wrapped_function)
        async def impl(this: AsyncApiT, /, *args: P.args, **kwargs: P.kwargs) -> R:
            this._verify_positional_keyword_args(args, kwargs)
            endpoint = f"{api_name}.{wrapped_function_name}"
            args_, kwargs_ = await this._additional_arguments_actions(endpoint, (args, kwargs))
            data = build_json_rpc_call(
                method=endpoint,
                params=this._serialize_params((args_, kwargs_)),
                id_=this._owner._id_for_jsonrpc_request(),
            )
            return cast(
                "R",
                await this._async_send_request(
                    wrapped_function_name,
                    method="POST",
                    expected_type=get_type_hints(wrapped_function)["return"],
                    data=data,
                ),
            )

        return Endpoint(impl, AbstractAsyncApi._endpoint_callbacks)

    @classmethod
    def endpoint_rest(cls) -> type[AsyncRestApiDefinitionHelper]:
        """Decorators of asynchronous REST endpoints of the API (`get`, `post`, ...)."""
        return AsyncRestApiDefinitionHelper
