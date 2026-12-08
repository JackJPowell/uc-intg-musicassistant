# Licenses

To generate the license overview file for remote-ui, [pip-licenses](https://pypi.org/project/pip-licenses/) is used
to extract the license information in JSON format. The output JSON is then transformed in a Markdown file with a
custom script.

Install only the runtime dependencies into an isolated environment and run the
license collector against that interpreter:

```shell
UV_PROJECT_ENVIRONMENT=/tmp/musicassistant-licenses uv sync --no-dev
uvx --with pip pip-licenses --python /tmp/musicassistant-licenses/bin/python \
  --with-description --with-urls \
  --with-license-file --no-license-path \
  --with-notice-file \
  --format=json > licenses.json
```

Transform:
```shell
cd tools
node transform-pip-licenses.js ../licenses.json licenses.md
```
