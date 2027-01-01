"""Tests for the OpenAPI 3.1 builder and models."""

from __future__ import annotations

import json
import unittest

from flowforge.openapi import (
    DuplicateOperationIdError,
    DuplicatePathError,
    Info,
    InvalidOperationError,
    InvalidParameterError,
    InvalidSchemaError,
    InvalidSecuritySchemeError,
    OpenApiBuilder,
    OpenApiValidationError,
    Operation,
    Parameter,
    ParameterLocation,
    PathItem,
    RequestBody,
    Response,
    SecurityScheme,
    Server,
    Tag,
    default_error_responses,
    dumps,
    integer,
    json_dumps,
    problem_schema,
    validate_openapi_document,
)


def make_builder() -> OpenApiBuilder:
    return OpenApiBuilder("Test API", "1.0.0", description="Test description")


def ok_response() -> Response:
    return Response(
        "200",
        "OK",
        content={"application/json": {"schema": {"type": "object"}}},
    )


def make_operation(
    method: str = "get",
    path: str = "/health",
    operation_id: str | None = None,
    **kwargs: object,
) -> Operation:
    kwargs.setdefault("responses", {"200": ok_response()})
    return Operation(method, path, operation_id=operation_id, **kwargs)


class BuilderStructureTests(unittest.TestCase):
    def test_minimal_document_structure(self) -> None:
        document = make_builder().build()
        self.assertEqual(document["openapi"], "3.1.0")
        self.assertEqual(document["info"]["title"], "Test API")
        self.assertEqual(document["info"]["version"], "1.0.0")
        self.assertEqual(document["paths"], {})
        self.assertNotIn("components", document)

    def test_info_optional_fields(self) -> None:
        info = Info(
            "API",
            "2.0",
            description="Desc",
            contact={"name": "Team", "email": "team@example.com"},
            license="MIT",
        )
        result = info.to_dict()
        self.assertEqual(result["description"], "Desc")
        self.assertEqual(result["contact"]["name"], "Team")
        self.assertEqual(result["license"], {"name": "MIT"})

    def test_info_license_mapping_preserved(self) -> None:
        info = Info("API", "1.0", license={"name": "Apache-2.0", "url": "https://example.com"})
        self.assertEqual(info.to_dict()["license"]["url"], "https://example.com")

    def test_info_license_requires_name(self) -> None:
        with self.assertRaises(OpenApiValidationError):
            Info("API", "1.0", license={"url": "https://example.com"})

    def test_builder_accepts_info_object(self) -> None:
        builder = OpenApiBuilder(Info("Custom", "9.0"))
        self.assertEqual(builder.build()["info"]["title"], "Custom")

    def test_builder_rejects_non_31_version(self) -> None:
        with self.assertRaises(OpenApiValidationError):
            OpenApiBuilder("API", "1.0", openapi_version="3.0.3")

    def test_add_servers_in_order(self) -> None:
        builder = make_builder()
        builder.add_server("https://api.example.com")
        builder.add_server(Server("https://staging.example.com", description="staging"))
        servers = builder.build()["servers"]
        self.assertEqual([server["url"] for server in servers], [
            "https://api.example.com",
            "https://staging.example.com",
        ])

    def test_add_server_mapping_with_variables(self) -> None:
        builder = make_builder()
        builder.add_server({
            "url": "https://{env}.example.com",
            "description": "environment",
            "variables": {"env": {"default": "prod"}},
        })
        server = builder.build()["servers"][0]
        self.assertEqual(server["variables"]["env"]["default"], "prod")

    def test_add_server_rejects_unknown_field(self) -> None:
        with self.assertRaises(OpenApiValidationError):
            make_builder().add_server({"url": "https://example.com", "unknown": True})

    def test_add_server_rejects_bad_type(self) -> None:
        with self.assertRaises(TypeError):
            make_builder().add_server(42)  # type: ignore[arg-type]

    def test_server_url_whitespace_rejected(self) -> None:
        with self.assertRaises(OpenApiValidationError):
            Server("https://bad url.example.com")

    def test_add_tag_and_description(self) -> None:
        builder = make_builder().add_tag("users", "User operations")
        self.assertEqual(builder.build()["tags"], [
            {"name": "users", "description": "User operations"}
        ])

    def test_add_tag_object(self) -> None:
        builder = make_builder().add_tag(Tag("admin", "Admin operations"))
        self.assertEqual(builder.build()["tags"][0]["name"], "admin")

    def test_add_tag_rejects_empty_name(self) -> None:
        with self.assertRaises(OpenApiValidationError):
            make_builder().add_tag("")

    def test_add_schema_components(self) -> None:
        builder = make_builder().add_schema(
            "User", {"type": "object", "properties": {"id": integer()}}
        )
        self.assertEqual(builder.build()["components"]["schemas"]["User"]["type"], "object")

    def test_add_schema_rejects_non_mapping(self) -> None:
        with self.assertRaises(InvalidSchemaError):
            make_builder().add_schema("User", "not-a-schema")  # type: ignore[arg-type]

    def test_add_schema_rejects_invalid_type(self) -> None:
        with self.assertRaises(InvalidSchemaError):
            make_builder().add_schema("Bad", {"type": "bogus"})

    def test_add_schema_rejects_invalid_pattern(self) -> None:
        with self.assertRaises(InvalidSchemaError):
            make_builder().add_schema("Bad", {"type": "string", "pattern": "["})

    def test_add_schema_forward_ref_allowed(self) -> None:
        builder = make_builder()
        builder.add_schema("A", {"$ref": "#/components/schemas/B"})
        builder.add_schema("B", {"type": "string"})
        self.assertIn("B", builder.build()["components"]["schemas"])

    def test_components_schemas_sorted(self) -> None:
        builder = make_builder().add_schema("Z", {"type": "string"}).add_schema("A", {"type": "string"})
        self.assertEqual(list(builder.build()["components"]["schemas"]), ["A", "Z"])

    def test_add_security_scheme_bearer(self) -> None:
        builder = make_builder().add_security_scheme(
            "bearerAuth", SecurityScheme.bearer(bearer_format="JWT")
        )
        scheme = builder.build()["components"]["securitySchemes"]["bearerAuth"]
        self.assertEqual(scheme, {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"})

    def test_add_security_scheme_basic(self) -> None:
        builder = make_builder().add_security_scheme("basicAuth", SecurityScheme.basic())
        scheme = builder.build()["components"]["securitySchemes"]["basicAuth"]
        self.assertEqual(scheme, {"type": "http", "scheme": "basic"})

    def test_add_security_scheme_api_key(self) -> None:
        builder = make_builder().add_security_scheme("apiKey", SecurityScheme.api_key("X-API-Key"))
        scheme = builder.build()["components"]["securitySchemes"]["apiKey"]
        self.assertEqual(scheme, {"type": "apiKey", "name": "X-API-Key", "in": "header"})

    def test_add_security_scheme_positional_api_key(self) -> None:
        scheme = SecurityScheme("apiKey", "X-Token", "cookie")
        self.assertEqual(scheme.to_dict()["in"], "cookie")

    def test_add_security_scheme_http_shorthand(self) -> None:
        scheme = SecurityScheme("http", "bearer")
        self.assertEqual(scheme.to_dict(), {"type": "http", "scheme": "bearer"})

    def test_add_security_scheme_oauth2(self) -> None:
        flows = {"clientCredentials": {"tokenUrl": "https://auth.example.com/token", "scopes": {"read": "Read"}}}
        builder = make_builder().add_security_scheme("oauth", SecurityScheme.oauth2(flows))
        scheme = builder.build()["components"]["securitySchemes"]["oauth"]
        self.assertEqual(scheme["flows"]["clientCredentials"]["scopes"]["read"], "Read")

    def test_add_security_scheme_mapping_in_alias(self) -> None:
        builder = make_builder().add_security_scheme(
            "api", {"type": "apiKey", "name": "X-Key", "in": "query"}
        )
        self.assertEqual(builder.build()["components"]["securitySchemes"]["api"]["in"], "query")

    def test_add_security_scheme_kwargs(self) -> None:
        builder = make_builder().add_security_scheme("api", type="apiKey", name="X-Key", in_="header")
        self.assertEqual(builder.build()["components"]["securitySchemes"]["api"]["name"], "X-Key")

    def test_add_security_scheme_rejects_invalid_type(self) -> None:
        with self.assertRaises(InvalidSecuritySchemeError):
            make_builder().add_security_scheme("bad", {"type": "http", "scheme": "digest"})

    def test_add_security_scheme_requires_definition(self) -> None:
        with self.assertRaises(InvalidSecuritySchemeError):
            make_builder().add_security_scheme("empty")

    def test_security_schemes_sorted(self) -> None:
        builder = make_builder()
        builder.add_security_scheme("z", SecurityScheme.basic())
        builder.add_security_scheme("a", SecurityScheme.bearer())
        self.assertEqual(list(builder.build()["components"]["securitySchemes"]), ["a", "z"])

    def test_tags_preserve_order(self) -> None:
        builder = make_builder().add_tag("b").add_tag("a")
        self.assertEqual([tag["name"] for tag in builder.build()["tags"]], ["b", "a"])

    def test_fluent_methods_return_self(self) -> None:
        builder = make_builder()
        returned = builder.add_server("https://example.com").add_tag("x").add_schema("X", {"type": "string"})
        self.assertIs(returned, builder)

    def test_build_deterministic_repeated(self) -> None:
        builder = make_builder().add_operation(make_operation("get", "/b", "b"))
        builder.add_operation(make_operation("get", "/a", "a"))
        self.assertEqual(builder.build(), builder.build())
        self.assertEqual(list(builder.build()["paths"]), ["/a", "/b"])


class BuilderOperationTests(unittest.TestCase):
    def test_add_operation_creates_path_item(self) -> None:
        builder = make_builder().add_operation(
            method="get", path="/users", operation_id="listUsers", summary="List users",
            responses={"200": ok_response()},
        )
        operation = builder.build()["paths"]["/users"]["get"]
        self.assertEqual(operation["operationId"], "listUsers")
        self.assertEqual(operation["summary"], "List users")

    def test_add_operation_positional_method_and_path(self) -> None:
        builder = make_builder().add_operation(
            "get", "/health", operation_id="health", responses={"200": ok_response()}
        )
        self.assertIn("get", builder.build()["paths"]["/health"])

    def test_add_operation_positional_path_then_method(self) -> None:
        builder = make_builder().add_operation(
            "/health", "get", operation_id="health", responses={"200": ok_response()}
        )
        self.assertIn("get", builder.build()["paths"]["/health"])

    def test_add_operation_object(self) -> None:
        operation = make_operation("post", "/users", "createUser")
        builder = make_builder().add_operation(operation)
        self.assertEqual(builder.build()["paths"]["/users"]["post"]["operationId"], "createUser")

    def test_add_operation_mapping(self) -> None:
        builder = make_builder().add_operation({
            "method": "get",
            "path": "/users",
            "operationId": "listUsers",
            "responses": {"200": {"description": "OK"}},
        })
        self.assertEqual(builder.build()["paths"]["/users"]["get"]["operationId"], "listUsers")

    def test_add_operation_mapping_override_summary(self) -> None:
        builder = make_builder().add_operation(
            {"method": "get", "path": "/users", "responses": {"200": {"description": "OK"}}},
            summary="Override",
        )
        self.assertEqual(builder.build()["paths"]["/users"]["get"]["summary"], "Override")

    def test_operation_groups_methods_under_path(self) -> None:
        builder = make_builder()
        builder.add_operation(make_operation("post", "/users", "createUser"))
        builder.add_operation(make_operation("get", "/users", "listUsers"))
        self.assertEqual(list(builder.build()["paths"]["/users"]), ["get", "post"])

    def test_operation_tags_and_description_serialized(self) -> None:
        operation = make_operation(
            "get", "/users", "listUsers", tags=["users"], description="List users"
        )
        result = make_builder().add_operation(operation).build()["paths"]["/users"]["get"]
        self.assertEqual(result["tags"], ["users"])
        self.assertEqual(result["description"], "List users")

    def test_operation_tags_single_string(self) -> None:
        operation = make_operation("get", "/users", "listUsers", tags="users")
        self.assertEqual(operation.tags, ("users",))

    def test_operation_method_normalized(self) -> None:
        self.assertEqual(make_operation("GET", "/x").method, "get")

    def test_invalid_operation_method_rejected(self) -> None:
        with self.assertRaises(InvalidOperationError):
            Operation("connect", "/x")

    def test_invalid_operation_path_rejected(self) -> None:
        with self.assertRaises(InvalidOperationError):
            Operation("get", "users")

    def test_unclosed_path_placeholder_rejected(self) -> None:
        with self.assertRaises(InvalidOperationError):
            Operation("get", "/users/{id")

    def test_duplicate_path_placeholder_rejected(self) -> None:
        with self.assertRaises(InvalidOperationError):
            Operation("get", "/users/{id}/posts/{id}")

    def test_empty_operation_id_rejected(self) -> None:
        with self.assertRaises(InvalidOperationError):
            Operation("get", "/x", operation_id="")

    def test_path_parameter_valid_both_ways(self) -> None:
        operation = make_operation(
            "get", "/users/{id}", "getUser",
            parameters=[Parameter("id", ParameterLocation.PATH, schema=integer())],
        )
        document = make_builder().add_operation(operation).build()
        parameter = document["paths"]["/users/{id}"]["get"]["parameters"][0]
        self.assertEqual(parameter["name"], "id")
        self.assertTrue(parameter["required"])

    def test_multiple_path_parameters_valid(self) -> None:
        operation = make_operation(
            "get", "/orgs/{org}/users/{id}", "getOrgUser",
            parameters=[Parameter("org", "path"), Parameter("id", "path")],
        )
        document = make_builder().add_operation(operation).build()
        self.assertEqual(len(document["paths"]["/orgs/{org}/users/{id}"]["get"]["parameters"]), 2)

    def test_path_parameter_missing_declaration_rejected(self) -> None:
        with self.assertRaises(InvalidParameterError) as ctx:
            make_builder().add_operation(make_operation("get", "/users/{id}", "getUser"))
        self.assertIn("id", str(ctx.exception))

    def test_path_parameter_extra_declaration_rejected(self) -> None:
        with self.assertRaises(InvalidParameterError):
            make_builder().add_operation(make_operation(
                "get", "/users", "listUsers",
                parameters=[Parameter("id", "path")],
            ))

    def test_path_parameter_required_false_rejected(self) -> None:
        with self.assertRaises(InvalidParameterError):
            Parameter("id", "path", required=False)

    def test_path_parameter_required_defaults_true(self) -> None:
        self.assertTrue(Parameter("id", "path").required)

    def test_duplicate_parameter_same_name_location_rejected(self) -> None:
        with self.assertRaises(InvalidParameterError):
            make_builder().add_operation(make_operation(
                "get", "/search", "search",
                parameters=[Parameter("q", "query"), Parameter("q", "query")],
            ))

    def test_same_name_different_location_allowed(self) -> None:
        operation = make_operation(
            "get", "/users/{id}", "getUser",
            parameters=[Parameter("id", "path"), Parameter("id", "query")],
        )
        self.assertEqual(len(make_builder().add_operation(operation).build()["paths"]["/users/{id}"]["get"]["parameters"]), 2)

    def test_duplicate_operation_id_rejected(self) -> None:
        builder = make_builder().add_operation(make_operation("get", "/a", "same"))
        with self.assertRaises(DuplicateOperationIdError) as ctx:
            builder.add_operation(make_operation("get", "/b", "same"))
        self.assertEqual(ctx.exception.operation_id, "same")

    def test_duplicate_path_and_method_rejected(self) -> None:
        builder = make_builder().add_operation(make_operation("get", "/a", "first"))
        with self.assertRaises(DuplicatePathError) as ctx:
            builder.add_operation(make_operation("get", "/a", "second"))
        self.assertEqual((ctx.exception.path, ctx.exception.method), ("/a", "get"))

    def test_same_path_different_methods_allowed(self) -> None:
        builder = make_builder()
        builder.add_operation(make_operation("get", "/a", "first"))
        builder.add_operation(make_operation("post", "/a", "second"))
        self.assertEqual(set(builder.build()["paths"]["/a"]), {"get", "post"})

    def test_operation_id_optional(self) -> None:
        builder = make_builder()
        builder.add_operation(make_operation("get", "/a"))
        builder.add_operation(make_operation("post", "/a"))
        self.assertNotIn("operationId", builder.build()["paths"]["/a"]["get"])

    def test_failed_add_does_not_mutate_builder(self) -> None:
        builder = make_builder().add_operation(make_operation("get", "/a", "first"))
        with self.assertRaises(DuplicatePathError):
            builder.add_operation(make_operation("get", "/a", "second"))
        self.assertEqual(len(builder.build()["paths"]), 1)

    def test_operation_security_serialized(self) -> None:
        operation = make_operation("get", "/secure", "secure", security={"bearerAuth": []})
        result = make_builder().add_operation(operation).build()["paths"]["/secure"]["get"]
        self.assertEqual(result["security"], [{"bearerAuth": []}])

    def test_operation_security_scopes_serialized(self) -> None:
        operation = make_operation(
            "get", "/secure", "secure",
            security=[{"oauth": ["read", "write"]}],
        )
        result = make_builder().add_operation(operation).build()["paths"]["/secure"]["get"]
        self.assertEqual(result["security"], [{"oauth": ["read", "write"]}])

    def test_operation_no_responses_allowed_for_validator(self) -> None:
        builder = make_builder().add_operation(Operation("get", "/empty", operation_id="empty"))
        issues = validate_openapi_document(builder.build())
        self.assertTrue(any(issue.path.endswith("/responses") for issue in issues))

    def test_response_order_numeric_then_default(self) -> None:
        operation = make_operation(
            "get", "/x", "x",
            responses={
                500: Response(500),
                200: Response(200),
                "default": Response("default"),
            },
        )
        responses = make_builder().add_operation(operation).build()["paths"]["/x"]["get"]["responses"]
        self.assertEqual(list(responses), ["200", "500", "default"])

    def test_operation_invalid_embedded_schema_rejected(self) -> None:
        operation = make_operation(
            "get", "/x", "x",
            parameters=[Parameter("q", "query", schema={"type": "bogus"})],
        )
        with self.assertRaises(InvalidSchemaError):
            make_builder().add_operation(operation)

    def test_path_item_model_serialization(self) -> None:
        item = PathItem("/x", {"get": make_operation("get", "/x", "x")})
        self.assertEqual(item.to_dict()["get"]["operationId"], "x")

    def test_operation_from_dict(self) -> None:
        operation = Operation.from_dict({
            "method": "post",
            "path": "/items",
            "operationId": "createItem",
            "requestBody": {"content": {"application/json": {"schema": {"type": "object"}}}},
            "responses": {"201": {"description": "Created"}},
        })
        self.assertEqual(operation.operation_id, "createItem")
        self.assertIsNotNone(operation.request_body)


class BuilderModelAndSerializationTests(unittest.TestCase):
    def test_request_body_content_wrapping(self) -> None:
        body = RequestBody(content={"application/json": {"type": "object"}}, required=True)
        result = body.to_dict()
        self.assertEqual(result["content"]["application/json"], {"schema": {"type": "object"}})
        self.assertTrue(result["required"])

    def test_request_body_preserves_media_object(self) -> None:
        body = RequestBody(content={"application/json": {"schema": {"type": "string"}, "example": "x"}})
        self.assertEqual(body.to_dict()["content"]["application/json"]["example"], "x")

    def test_response_status_normalization(self) -> None:
        response = Response(200)
        self.assertEqual(response.status, "200")
        self.assertEqual(response.description, "OK")
        default = Response("default")
        self.assertEqual(default.description, "Error")

    def test_response_invalid_status_rejected(self) -> None:
        for status in (99, 600, "2XX", True):
            with self.subTest(status=status):
                with self.assertRaises(OpenApiValidationError):
                    Response(status)

    def test_response_headers_parameter_serialization(self) -> None:
        response = Response(
            "200", "OK",
            headers={"X-Rate": Parameter("X-Rate", "header", schema=integer())},
        )
        header = response.to_openapi()["headers"]["X-Rate"]
        self.assertEqual(header, {"schema": {"type": "integer"}})
        self.assertNotIn("name", header)

    def test_parameter_from_dict(self) -> None:
        parameter = Parameter.from_dict({"name": "q", "in": "query", "schema": {"type": "string"}})
        self.assertEqual(parameter.location, ParameterLocation.QUERY)

    def test_default_error_responses_module_helper(self) -> None:
        responses = default_error_responses()
        self.assertEqual(list(responses), ["400", "401", "403", "404", "500"])
        schema = responses["400"].content["application/problem+json"]["schema"]
        self.assertEqual(schema["$ref"], "#/components/schemas/Problem")

    def test_default_error_responses_custom_status(self) -> None:
        responses = default_error_responses(statuses=(418,))
        self.assertEqual(responses["418"].description, "I'm a Teapot")

    def test_builder_default_error_responses_adds_problem_schema(self) -> None:
        builder = make_builder()
        responses = builder.default_error_responses()
        document = builder.build()
        self.assertIn("Problem", document["components"]["schemas"])
        self.assertEqual(responses["500"].status, "500")

    def test_problem_schema_has_required_fields(self) -> None:
        schema = problem_schema()
        self.assertIn("title", schema["required"])
        self.assertIn("status", schema["required"])

    def test_json_dumps_compact_and_sorted(self) -> None:
        builder = make_builder().add_operation(make_operation("get", "/x", "x"))
        text = json_dumps(builder)
        parsed = json.loads(text)
        self.assertEqual(list(parsed), sorted(parsed))
        self.assertNotIn(": ", text)

    def test_dumps_with_indent(self) -> None:
        text = dumps(make_builder().build(), indent=2)
        self.assertIn("\n", text)
        self.assertEqual(json.loads(text)["info"]["title"], "Test API")

    def test_builder_to_json(self) -> None:
        builder = make_builder().add_operation(make_operation("get", "/x", "x"))
        self.assertEqual(json.loads(builder.to_json())["paths"]["/x"]["get"]["operationId"], "x")


if __name__ == "__main__":
    unittest.main()
