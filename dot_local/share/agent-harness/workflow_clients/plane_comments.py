def pause_note(note, item_id):
    return bool(item_id) and note.get("external_source") == "plane-order" and note.get("external_id") == item_id
