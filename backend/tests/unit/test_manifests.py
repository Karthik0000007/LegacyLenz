from legacylens.analyzers.manifests import (
    analyze_package_json,
    analyze_pom,
    analyze_pyproject,
    analyze_requirements,
)

POM = """<project>
  <parent><groupId>p</groupId><artifactId>parent</artifactId></parent>
  <dependencyManagement><dependencies><dependency>
    <groupId>managed</groupId><artifactId>only</artifactId>
  </dependency></dependencies></dependencyManagement>
  <dependencies>
    <dependency>
      <groupId>org.x</groupId>
      <artifactId>web</artifactId>
      <version>1.2</version>
      <exclusions><exclusion><artifactId>no</artifactId></exclusion></exclusions>
    </dependency>
    <dependency><groupId>t</groupId><artifactId>t</artifactId><scope>test</scope></dependency>
  </dependencies>
</project>"""


def read(result):  # type: ignore[no-untyped-def]
    keys = ("name", "version", "scope")
    return [(*(f.attributes[k] for k in keys), f.start_line) for f in result.facts]


def test_pom() -> None:
    assert read(analyze_pom("pom.xml", POM)) == [
        ("org.x:web", "1.2", "runtime", 7),
        ("t:t", None, "test", 13),
    ]


def test_pom_with_entities_is_rejected() -> None:
    bomb = '<!DOCTYPE a [<!ENTITY x "xx"><!ENTITY y "&x;&x;">]><project>&y;</project>'
    result = analyze_pom("pom.xml", bomb)
    assert (result.status, result.issues[0].code) == ("failed", "DTD_REJECTED")


def test_requirements() -> None:
    result = analyze_requirements(
        "r.txt", "# c\na[x]>=1,<2 ; python_version>'3'\n-r other.txt\nb\n"
    )
    assert read(result) == [("a", ">=1,<2", "runtime", 2), ("b", None, "runtime", 4)]
    assert (result.status, result.issues[0].line) == ("partial", 3)


def test_package_json_and_pyproject() -> None:
    package = '{\n"dependencies": {\n"a": "^1"\n},\n"devDependencies": {\n"b": "2"\n}\n}'
    assert read(analyze_package_json("package.json", package)) == [
        ("a", "^1", "runtime", 3),
        ("b", "2", "dev", 6),
    ]
    project = '[project]\nname = "x"\ndependencies = [\n  "httpx>=1",\n]\n'
    assert read(analyze_pyproject("pyproject.toml", project)) == [("httpx", ">=1", "runtime", 4)]
    for broken in (analyze_package_json, analyze_pyproject, analyze_pom):
        assert broken("x", "{[").status == "failed"
