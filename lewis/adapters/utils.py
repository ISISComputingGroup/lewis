import inspect
import re
from collections.abc import Callable, Sequence
from typing import Any

from lewis.core.devices import DeviceBase, InterfaceBase


class PatternMatcher:
    """
    This class defines an interface for general command-matchers that use any kind of
    technique to match a certain request in string form. It is used by :class:`Func` to check
    whether a request can be processed using a function and to extract any function arguments.

    Sub-classes must implement all defined abstract methods/properties.

    .. seealso::

        :class:`regex`, :class:`scanf` are concrete implementations of this class.
    """

    def __init__(self, pattern) -> None:
        self._pattern = pattern

    @property
    def pattern(self):
        """The pattern definition used for matching a request."""
        return self._pattern

    @property
    def arg_count(self) -> int:
        """Number of arguments that are matched in a request."""
        raise NotImplementedError("The arg_count property must be implemented.")

    @property
    def argument_mappings(self) -> Sequence[Callable] | None:
        """Mapping functions that can be applied to the arguments returned by :meth:`match`."""
        raise NotImplementedError("The argument_mappings property must be implemented.")

    def match(self, request) -> Sequence[Any] | None:
        """
        Tries to match the request against the internally stored pattern. Returns any matched
        function arguments.

        :param request: Request to attempt matching.
        :return: List of matched argument values (possibly empty) or None if not matching.
        """
        raise NotImplementedError("The match-method must be implemented.")


class regex(PatternMatcher):
    """
    Implementation of :class:`PatternMatcher` that compiles the specified pattern into a regular
    expression.
    """

    def __init__(self, pattern) -> None:
        super().__init__(pattern)

        self.compiled_pattern = re.compile(pattern.encode())

    @property
    def arg_count(self):
        return self.compiled_pattern.groups

    @property
    def argument_mappings(self) -> None:
        return None

    def match(self, request):
        match = self.compiled_pattern.match(request)

        if match is None:
            return None

        return match.groups()


class Func:
    """
    Objects of this type connect a callable object to a pattern matcher (:class:`PatternMatcher`),
    which currently comprises :class:`regex` and :class:`scanf`. Strings are also
    accepted, they are treated like a regular expression internally. This preserves default
    behavior from older versions of Lewis.

    In general, Func-objects should not be created directly, instead they are created by one of
    the sub-classes of :class:`CommandBase` using :meth:`~CommandBase.bind`.

    Function arguments are indicated by groups in the regular expression. The number of
    groups has to match the number of arguments of the function. In earlier versions of Lewis it
    was possible to pass flags to ``re.compile``, this has been removed for consistency issues
    in :class:`Var`. It is however still possible to use the exact same flags as part of the
    regular expression. In the documentation of re_, this is outlined, simply add a group to the
    expression that contains the flags, for example ``(?i)`` to make the expression case
    insensitive. This special group does not count towards the matching groups used for argument
    capture.

    The optional argument_mappings can be an iterable of callables with one parameter of the
    same length as the number of arguments of the function. The first parameter will be
    transformed using the first function, the second using the second function and so on.
    This can be useful to automatically transform strings provided by the adapter into a proper
    data type such as ``int`` or ``float`` before they are passed to the function. In case the
    pattern is of type :class:`scanf`, this is optional (but will override the mappings
    provided by the matcher).

    The return_mapping argument is similar, it should map the return value of the function
    to a string. The default map function only does that when the supplied value
    is not None. It can also be set to a numeric value or a string constant so that the
    command always returns the same value. If it is ``None``, the return value is not
    modified at all.

    Finally, documentation can be provided by passing the doc-argument. If it is omitted,
    the docstring of the bound function is used and if that is not present, left empty.

    :param func: Function to be called when pattern matches or member of device/interface.
    :param pattern: :class:`regex`, :class:`scanf` object or string.
    :param argument_mappings: Iterable with mapping functions from string to some type.
    :param return_mapping: Mapping function for return value of method.
    :param doc: Description of the command. If not supplied, the docstring is used.

    :raises: RuntimeError: If the function cannot be mapped for any reason.

    .. _re: https://docs.python.org/2/library/re.html#regular-expression-syntax
    """

    def __init__(
        self, func, pattern, argument_mappings=None, return_mapping=None, doc=None
    ) -> None:
        if not callable(func):
            raise RuntimeError("Can not construct a Func-object from a non callable object.")  # ruff: ignore[TRY004]

        self.func = func

        func_name = getattr(func, "__name__", repr(func))

        if isinstance(pattern, str):
            try:
                pattern = regex(pattern)
            except re.error as e:
                raise RuntimeError(
                    f"The pattern '{pattern}' for function '{func_name}' is invalid regex: {e}"
                )

        self.matcher = pattern

        if argument_mappings is None:
            argument_mappings = self.matcher.argument_mappings or None

        try:
            inspect.getcallargs(func, *[None] * self.matcher.arg_count)
        except TypeError:
            raise RuntimeError(
                f"The number of arguments for function '{func_name}' matched by pattern "
                f"'{self.matcher.pattern}' is not compatible with number of defined "
                f"groups in pattern ({self.matcher.arg_count})."
            )

        if argument_mappings is not None and (self.matcher.arg_count != len(argument_mappings)):
            raise RuntimeError(
                f"Supplied argument mappings for function matched by pattern '{self.matcher}' specify {len(argument_mappings)} "
                f"argument(s), but the function has {self.matcher.arg_count} arguments."
            )

        self.argument_mappings = argument_mappings
        self.return_mapping = return_mapping
        self.doc = doc or (inspect.getdoc(self.func) if callable(self.func) else None)

    def can_process(self, request):
        return self.matcher.match(request) is not None

    def process_request(self, request):
        match = self.matcher.match(request)

        if match is None:
            raise RuntimeError("Request can not be processed.")

        args = self.map_arguments(match)

        return self.map_return_value(self.func(*args))

    def map_arguments(self, arguments):
        """
        Returns the mapped function arguments. If no mapping functions are defined, the arguments
        are returned as they were supplied.

        :param arguments: List of arguments for bound function as strings.
        :return: Mapped arguments.
        """
        if self.argument_mappings is None:
            return arguments

        return [f(a) for f, a in zip(self.argument_mappings, arguments)]

    def map_return_value(self, return_value):
        """
        Returns the mapped return_value of a processed request. If no return_mapping has been
        defined, the value is returned as is. If return_mapping is a static value, that value
        is returned, ignoring return_value completely.

        :param return_value: Value to map.
        :return: Mapped return value.
        """
        if callable(self.return_mapping):
            return self.return_mapping(return_value)

        if self.return_mapping is not None:
            return self.return_mapping

        return return_value


class CommandBase:
    """
    This is the common base class of :class:`Cmd` and :class:`Var`. The concept of commands for
    the stream adapter is based on connecting a callable object to a pattern that matches an
    inbound request.

    The type of pattern can be either an implementation of :class:`PatternMatcher`
    (regex or scanf format specification) or a plain string (which is treated as a regular
    expression).

    For free function and lambda expressions this is straightforward: the function object can
    simply be stored together with the pattern. Most often however, the callable
    is a method of the device or interface object - these do not exist when the commands are
    defined.

    This problem is solved by introducing a "bind"-step in :class:`StreamAdapter`. So instead
    of a function object, both :class:`Cmd` and :class:`Var` store the name of a member of device
    or interface. At "bind-time", this is translated into the correct callable.

    So instead of using :class:`Cmd` or :class:`Var` directly, both classes' :meth:`bind`-methods
    return an iterable of :class:`Func`-objects which can be used for processing requests.
    :class:`StreamAdapter` performs this bind-step when it's constructed. For details regarding
    the implementations, please see the corresponding classes.

    .. seealso::

        Please take a look at :class:`Cmd` for exposing callable objects or methods of
        device/interface and :class:`Var` for exposing attributes and properties.

        To see how argument_mappings, return_mapping and doc are applied, please look at
        :class:`Func`.

    :param func: Function to be called when pattern matches or member of device/interface.
    :param pattern: Pattern to match (:class:`PatternMatcher` or string).
    :param argument_mappings: Iterable with mapping functions from string to some type.
    :param return_mapping: Mapping function for return value of method.
    :param doc: Description of the command. If not supplied, the docstring is used.
    """

    def __init__(
        self, func, pattern, argument_mappings=None, return_mapping=None, doc=None
    ) -> None:
        super().__init__()

        self.func = func
        self.pattern = pattern
        self.argument_mappings = argument_mappings
        self.return_mapping = return_mapping
        self.doc = doc

    def bind(self, target) -> "list[Func] | None":
        raise NotImplementedError("Binders need to implement the bind method.")


class Cmd(CommandBase):
    """
    This class is an implementation of :class:`CommandBase` that can expose a callable object
    or a named method of the device/interface controlled by :class:`StreamAdapter`.

    .. sourcecode:: Python

        def random():
            return 6

        SomeInterface(InterfaceBase):
            commands = {
                Cmd(lambda: 4, pattern='^R$', doc='Returns a random number.'),
                Cmd('random', pattern='^RR$', doc='Better random number.'),
                Cmd(random, pattern='^RRR$', doc='The best random number.'),
            }

            def random(self):
                return 5

    The interface defined by the above example has three commands, ``R`` which calls a lambda
    function that always returns 4, ``RR``, which calls ``SomeInterface.random`` and returns 5 and
    lastly ``RRR`` which calls the free function defined above and returns the best random number.

    For a detailed explanation of requirements to the constructor arguments, please refer to the
    documentation of :class:`Func`, to which the arguments are forwarded.

    .. seealso ::

        :class:`Var` exposes attributes and properties of a device object. The documentation
        of :class:`Func` provides more information about the common constructor arguments.

    :param func: Function to be called when pattern matches or member of device/interface.
    :param pattern: Pattern to match (:class:`PatternMatcher` or string).
    :param argument_mappings: Iterable with mapping functions from string to some type.
    :param return_mapping: Mapping function for return value of method.
    :param doc: Description of the command. If not supplied, the docstring is used.
    """

    def __init__(
        self,
        func,
        pattern,
        argument_mappings=None,
        return_mapping=lambda x: None if x is None else str(x),
        doc=None,
    ) -> None:
        super().__init__(func, pattern, argument_mappings, return_mapping, doc)

    def bind(self, target):
        method = self.func if callable(self.func) else getattr(target, self.func, None)

        if method is None:
            return None

        return [
            Func(
                method,
                self.pattern,
                self.argument_mappings,
                self.return_mapping,
                self.doc,
            )
        ]


class Var(CommandBase):
    r"""
    With this implementation of :class:`CommandBase` it's possible to expose plain data attributes
    or properties of device or interface. Getting and setting a value are separate procedures
    which both have their own pattern, read_pattern and write_pattern to match a command each.
    Please note that write_pattern has to have exactly one group defined to match a parameter.

    Due to this separation, parameters can be made read-only, write-only or read-write in the
    interface:

    .. sourcecode:: Python

        class SomeInterface(InterfaceBase):
            commands = {
                Var('foo', read_pattern='^F$', write_pattern=r'^F=(\d+)$',
                    argument_mappings=(int,), doc='An integer attribute.'),
                Var('bar' read_pattern='^B$')
            }

            foo = 10

            @property
            def bar(self):
                return self.foo + 5

            @bar.setter
            def bar(self, new_bar):
                self.foo = new_bar - 5

    In the above example, the foo attribute can be read and written, it's automatically converted
    to an integer, while bar is a property that can only be read via the stream protocol.

    .. seealso::

        For exposing methods and free functions, there's the :class:`Cmd`-class.

    :param target_member: Attribute or property of device/interface to expose.
    :param read_pattern: Pattern to match for getter (:class:`PatternMatcher` or string).
    :param write_pattern: Pattern to match for setter (:class:`PatternMatcher` or string).
    :param argument_mappings: Iterable with mapping functions from string to some type,
                              only applied to setter.
    :param return_mapping: Mapping function for return value of method,
                           applied to getter and setter.
    :param doc: Description of the command. If not supplied, the docstring is used. For plain data
                attributes the only way to get docs is to supply this argument.
    """

    def __init__(
        self,
        target_member,
        read_pattern=None,
        write_pattern=None,
        argument_mappings=None,
        return_mapping=lambda x: None if x is None else str(x),
        doc=None,
    ) -> None:
        super().__init__(target_member, None, argument_mappings, return_mapping, doc)

        self.target = None

        self.read_pattern = read_pattern
        self.write_pattern = write_pattern

    def bind(self, target):
        if self.func not in dir(target):
            return None

        funcs = []

        if self.read_pattern is not None:

            def getter():
                return getattr(target, self.func)

            # Copy docstring if target is a @property
            prop = getattr(type(target), self.func, None)
            if prop and inspect.isdatadescriptor(prop):
                getter.__doc__ = "Getter: " + (inspect.getdoc(prop) or "")

            funcs.append(
                Func(
                    getter,
                    self.read_pattern,
                    return_mapping=self.return_mapping,
                    doc=self.doc,
                )
            )

        if self.write_pattern is not None:

            def setter(new_value) -> None:
                setattr(target, self.func, new_value)

            # Copy docstring if target is a @property
            prop = getattr(type(target), self.func, None)
            if prop and inspect.isdatadescriptor(prop):
                setter.__doc__ = "Setter: " + (inspect.getdoc(prop) or "")

            funcs.append(
                Func(
                    setter,
                    self.write_pattern,
                    argument_mappings=self.argument_mappings,
                    return_mapping=self.return_mapping,
                    doc=self.doc,
                )
            )

        return funcs


def bind_commands(
    commands: list[Cmd | Var] | None, interface: InterfaceBase, device: DeviceBase | None
) -> list[Func]:
    """
    This method is a helper for implementing ``_bind_device``
    from :class:`~lewis.core.devices.InterfaceBase`.
    It binds Cmd and Var definitions to implementations in Interface and Device.
    """
    patterns = set()

    bound_commands = []

    for cmd in commands or []:
        bound: list[Func] | None = cmd.bind(interface) or cmd.bind(device) or None

        if bound is None:
            raise RuntimeError(
                f"Unable to produce callable object for non-existing member '{cmd.func}' "
                "of device or interface."
            )

        for bound_cmd in bound:
            pattern = bound_cmd.matcher.pattern
            if pattern in patterns:
                raise RuntimeError(
                    f"The regular expression {pattern} is associated with multiple commands."
                )

            patterns.add(pattern)

            bound_commands.append(bound_cmd)
    return bound_commands
