from acmesdk import Client, Query


def load_row():
    rows = Query.fetch("t")
    return rows[0]


def read_text(client: Client):
    result = client.generate("hi")
    return result[0].text
