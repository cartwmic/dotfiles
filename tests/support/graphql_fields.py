"""For a fake `gh`: answer a GraphQL query as GitHub does, with only the fields the query asks for, so a field dropped from the real query fails the tests."""
import re


def requested(query):
    """The fields a query asks for, as nested dicts. Arguments are skipped; the fields of `... on Type { }` count for the field around it."""
    tokens = iter(re.findall(r"\.\.\.\s*on\s+\w+|\w+|[{}()]", re.sub(r"\$\w+", "", query)))

    def fields():
        found, name = {}, None
        for token in tokens:
            if token == "(":
                depth = 1
                while depth:
                    depth += {"(": 1, ")": -1}.get(next(tokens), 0)
            elif token == "{":
                found.setdefault(name, {}).update(fields())
            elif token == "}":
                break
            else:
                name = token
                found.setdefault(name, {})
        for fragment in [name for name in found if name.startswith("...")]:
            found.update(found.pop(fragment))
        return found

    return next(iter(fields().values()))  # the operation (query or mutation) holds everything else


def pick(fields, value):
    if isinstance(value, list):
        return [pick(fields, item) for item in value]
    if not isinstance(value, dict):
        assert not fields or value is None, "the query asks for fields of a plain value"
        return value
    assert fields, "the query must name the fields it wants of an object"
    return {name: pick(fields[name], item) for name, item in value.items() if name in fields}


def answer(query, data):
    """`data` (all the fake knows) cut down to what the query asks for."""
    return {"data": pick(requested(query), data)}


def page_cursor(query, connection):
    """The name of the variable the query pages this connection with, else None."""
    found = re.search(r"\b%s\s*\([^)]*\bafter\s*:\s*\$(\w+)" % connection, query)
    return found and found.group(1)
