from acmesdk import Client, Query


def load_row():
    rows = Query.fetch("t")
    return rows[0]


def read_text(client: Client):
    r = client.generate(prompt="x")
    text = r[0].text
    return text
