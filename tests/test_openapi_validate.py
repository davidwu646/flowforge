"""Tests for structural OpenAPI 3.1 document validation."""

from __future__ import annotations

import unittest

from flowforge.openapi import has_errors, validate_openapi_document


def valid_document() -> dict[str, object]:
    return {
        "openapi": "3.1.0",
        "info": {"title": "Test API", "version": "1.0.0"},
        "paths": {
            "/items": {
                "get": {
                    "operationId": "listItems",
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    }


class DocumentTopLevelTests(unittest.TestCase):
    def test_valid_document_has_no_issues(self) -> None:
        self.assertEqual(validate_openapi_document(valid_document()), [])

    def test_non_mapping_document(self) -> None:
        issues = validate_openapi_document([])
        self.assertEqual(len(issues), 1)
        self.assertEqual((issues[0].severity, issues[0].path), ("error", ""))

    def test_missing_openapi(self) -> None:
        document = valid_document()
        del document["openapi"]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/openapi" and issue.severity == "error" for issue in issues))

    def test_missing_info(self) -> None:
        document = valid_document()
        del document["info"]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/info" and issue.severity == "error" for issue in issues))

    def test_missing_paths(self) -> None:
        document = valid_document()
        del document["paths"]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths" and issue.severity == "error" for issue in issues))

    def test_openapi_wrong_type(self) -> None:
        document = valid_document()
        document["openapi"] = 3.1
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/openapi" and "version" in issue.message for issue in issues))

    def test_openapi_empty_string(self) -> None:
        document = valid_document()
        document["openapi"] = ""
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/openapi" for issue in issues))

    def test_openapi_30_is_warning(self) -> None:
        document = valid_document()
        document["openapi"] = "3.0.3"
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.severity == "warning" and issue.path == "/openapi" for issue in issues))
        self.assertFalse(has_errors(issues))


class DocumentInfoTests(unittest.TestCase):
    def test_info_must_be_object(self) -> None:
        document = valid_document()
        document["info"] = []
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/info" and issue.severity == "error" for issue in issues))

    def test_info_missing_title(self) -> None:
        document = valid_document()
        del document["info"]["title"]  # type: ignore[index]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/info/title" for issue in issues))

    def test_info_missing_version(self) -> None:
        document = valid_document()
        del document["info"]["version"]  # type: ignore[index]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/info/version" for issue in issues))

    def test_info_empty_title(self) -> None:
        document = valid_document()
        document["info"]["title"] = "  "  # type: ignore[index]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/info/title" for issue in issues))

    def test_info_description_type(self) -> None:
        document = valid_document()
        document["info"]["description"] = 42  # type: ignore[index]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/info/description" for issue in issues))

    def test_info_contact_type(self) -> None:
        document = valid_document()
        document["info"]["contact"] = "team"  # type: ignore[index]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/info/contact" for issue in issues))

    def test_info_license_type(self) -> None:
        document = valid_document()
        document["info"]["license"] = 1  # type: ignore[index]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/info/license" for issue in issues))

    def test_info_license_string_allowed(self) -> None:
        document = valid_document()
        document["info"]["license"] = "MIT"  # type: ignore[index]
        self.assertEqual(validate_openapi_document(document), [])


class DocumentPathsAndResponsesTests(unittest.TestCase):
    def test_paths_must_be_object(self) -> None:
        document = valid_document()
        document["paths"] = []
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths" for issue in issues))

    def test_paths_must_not_be_empty(self) -> None:
        document = valid_document()
        document["paths"] = {}
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths" and "empty" in issue.message for issue in issues))

    def test_path_key_must_start_with_slash(self) -> None:
        document = valid_document()
        document["paths"] = {"items": {}}
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths/items" for issue in issues))

    def test_path_item_must_be_object(self) -> None:
        document = valid_document()
        document["paths"] = {"/items": []}
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths/~1items" for issue in issues))

    def test_operation_must_be_object(self) -> None:
        document = valid_document()
        document["paths"] = {"/items": {"get": "bad"}}
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths/~1items/get" for issue in issues))

    def test_operation_missing_responses(self) -> None:
        document = valid_document()
        del document["paths"]["/items"]["get"]["responses"]  # type: ignore[index]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths/~1items/get/responses" for issue in issues))

    def test_operation_responses_must_be_object(self) -> None:
        document = valid_document()
        document["paths"]["/items"]["get"]["responses"] = []  # type: ignore[index]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths/~1items/get/responses" for issue in issues))

    def test_operation_responses_must_not_be_empty(self) -> None:
        document = valid_document()
        document["paths"]["/items"]["get"]["responses"] = {}  # type: ignore[index]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths/~1items/get/responses" for issue in issues))

    def test_response_status_boundaries_valid(self) -> None:
        document = valid_document()
        document["paths"]["/items"]["get"]["responses"] = {  # type: ignore[index]
            "100": {"description": "Continue"},
            "599": {"description": "Custom"},
            "default": {"description": "Error"},
        }
        self.assertEqual(validate_openapi_document(document), [])

    def test_response_status_invalid_values(self) -> None:
        for status in ("99", "600", "2XX", "abc"):
            with self.subTest(status=status):
                document = valid_document()
                document["paths"]["/items"]["get"]["responses"] = {status: {"description": "Bad"}}  # type: ignore[index]
                issues = validate_openapi_document(document)
                self.assertTrue(any(issue.path == f"/paths/~1items/get/responses/{status}" for issue in issues))

    def test_response_must_be_object(self) -> None:
        document = valid_document()
        document["paths"]["/items"]["get"]["responses"] = {"200": "OK"}  # type: ignore[index]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths/~1items/get/responses/200" for issue in issues))

    def test_duplicate_operation_id_reported(self) -> None:
        document = valid_document()
        document["paths"]["/other"] = {  # type: ignore[index]
            "get": {
                "operationId": "listItems",
                "responses": {"200": {"description": "OK"}},
            }
        }
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths/~1other/get/operationId" for issue in issues))


class DocumentParameterTests(unittest.TestCase):
    def test_duplicate_parameter_same_name_and_in(self) -> None:
        document = valid_document()
        document["paths"]["/items"]["get"]["parameters"] = [  # type: ignore[index]
            {"name": "q", "in": "query"},
            {"name": "q", "in": "query"},
        ]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths/~1items/get/parameters/1" for issue in issues))

    def test_duplicate_parameter_across_path_and_operation(self) -> None:
        document = valid_document()
        document["paths"]["/items"]["parameters"] = [{"name": "id", "in": "query"}]  # type: ignore[index]
        document["paths"]["/items"]["get"]["parameters"] = [{"name": "id", "in": "query"}]  # type: ignore[index]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths/~1items/get/parameters/0" for issue in issues))

    def test_same_parameter_name_different_location_allowed(self) -> None:
        document = valid_document()
        document["paths"]["/items"]["get"]["parameters"] = [  # type: ignore[index]
            {"name": "id", "in": "path"},
            {"name": "id", "in": "query"},
        ]
        self.assertEqual(validate_openapi_document(document), [])

    def test_parameters_must_be_array(self) -> None:
        document = valid_document()
        document["paths"]["/items"]["get"]["parameters"] = {}  # type: ignore[index]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths/~1items/get/parameters" for issue in issues))

    def test_parameter_missing_name(self) -> None:
        document = valid_document()
        document["paths"]["/items"]["get"]["parameters"] = [{"in": "query"}]  # type: ignore[index]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths/~1items/get/parameters/0/name" for issue in issues))

    def test_parameter_invalid_location(self) -> None:
        document = valid_document()
        document["paths"]["/items"]["get"]["parameters"] = [{"name": "x", "in": "body"}]  # type: ignore[index]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths/~1items/get/parameters/0/in" for issue in issues))


class DocumentRefAndSecurityTests(unittest.TestCase):
    def test_local_ref_exists(self) -> None:
        document = valid_document()
        document["components"] = {"schemas": {"User": {"type": "object"}}}
        document["paths"]["/items"]["get"]["responses"]["200"]["content"] = {  # type: ignore[index]
            "application/json": {"schema": {"$ref": "#/components/schemas/User"}}
        }
        self.assertEqual(validate_openapi_document(document), [])

    def test_local_ref_missing(self) -> None:
        document = valid_document()
        document["paths"]["/items"]["get"]["responses"]["200"]["content"] = {  # type: ignore[index]
            "application/json": {"schema": {"$ref": "#/components/schemas/Missing"}}
        }
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path.endswith("/$ref") and "Missing" in issue.message for issue in issues))

    def test_ref_non_string(self) -> None:
        document = valid_document()
        document["paths"]["/items"]["get"]["responses"]["200"]["content"] = {  # type: ignore[index]
            "application/json": {"schema": {"$ref": 1}}
        }
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path.endswith("/$ref") and "$ref must be a string" in issue.message for issue in issues))

    def test_external_ref_ignored(self) -> None:
        document = valid_document()
        document["paths"]["/items"]["get"]["responses"]["200"]["content"] = {  # type: ignore[index]
            "application/json": {"schema": {"$ref": "https://example.com/schema.json"}}
        }
        self.assertEqual(validate_openapi_document(document), [])

    def test_ref_escaped_pointer_exists(self) -> None:
        document = valid_document()
        document["components"] = {"schemas": {"a/b": {"type": "string"}}}
        document["paths"]["/items"]["get"]["responses"]["200"]["content"] = {  # type: ignore[index]
            "application/json": {"schema": {"$ref": "#/components/schemas/a~1b"}}
        }
        self.assertEqual(validate_openapi_document(document), [])

    def test_security_requirement_scheme_exists(self) -> None:
        document = valid_document()
        document["components"] = {"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}}}
        document["paths"]["/items"]["get"]["security"] = [{"bearerAuth": []}]  # type: ignore[index]
        self.assertEqual(validate_openapi_document(document), [])

    def test_security_requirement_scheme_missing(self) -> None:
        document = valid_document()
        document["paths"]["/items"]["get"]["security"] = [{"bearerAuth": []}]  # type: ignore[index]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths/~1items/get/security/0/bearerAuth" for issue in issues))

    def test_top_level_security_scheme_missing(self) -> None:
        document = valid_document()
        document["security"] = [{"apiKey": []}]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/security/0/apiKey" for issue in issues))

    def test_security_must_be_array(self) -> None:
        document = valid_document()
        document["paths"]["/items"]["get"]["security"] = {"bearerAuth": []}  # type: ignore[index]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths/~1items/get/security" for issue in issues))

    def test_security_schemes_must_be_object(self) -> None:
        document = valid_document()
        document["components"] = {"securitySchemes": []}
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/components/securitySchemes" for issue in issues))

    def test_components_must_be_object(self) -> None:
        document = valid_document()
        document["components"] = []
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/components" for issue in issues))

    def test_issue_to_dict(self) -> None:
        issue = validate_openapi_document([])[0]
        self.assertEqual(issue.to_dict(), {"severity": "error", "path": "", "message": "OpenAPI document must be an object"})

    def test_has_errors_helper(self) -> None:
        self.assertFalse(has_errors(validate_openapi_document(valid_document())))
        self.assertTrue(has_errors(validate_openapi_document({})))

    def test_issues_sorted_errors_before_warnings(self) -> None:
        document = valid_document()
        document["openapi"] = "3.0.3"
        document["paths"] = {}
        issues = validate_openapi_document(document)
        self.assertEqual(issues[0].severity, "error")
        self.assertEqual(issues[-1].severity, "warning")

    def test_path_pointer_escaping(self) -> None:
        document = valid_document()
        document["paths"]["/items"]["get"]["responses"] = {}  # type: ignore[index]
        issues = validate_openapi_document(document)
        self.assertTrue(any(issue.path == "/paths/~1items/get/responses" for issue in issues))


if __name__ == "__main__":
    unittest.main()
