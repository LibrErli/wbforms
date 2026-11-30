FROM python:3.12-alpine
LABEL authors="tholzheim"

WORKDIR /app
COPY . .

RUN python -m pip install --upgrade pip

# git is needed by pip to resolve the git+https dependency (gnd2wikibase)
RUN apk add --no-cache git

RUN pip install .
EXPOSE 8000

CMD ["python", "src/wbforms/main.py"]