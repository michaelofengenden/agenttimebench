from agenttime100.clean import strip_time_limits


def test_known_sentences_are_removed():
    text, removed = strip_time_limits("Fit the model.\n\nYou have 28800 seconds to complete this task.\n")
    assert text == "Fit the model.\n" and removed == ["You have 28800 seconds to complete this task."]
    text, removed = strip_time_limits("Port the app. You have up to 2 hours. Tests must pass.")
    assert text == "Port the app. Tests must pass." and len(removed) == 1
    text, removed = strip_time_limits("Scan the receipts.\n\nYou have up to 20 minutes (1200 seconds) to complete this task.\n")
    assert text == "Scan the receipts.\n" and removed == ["You have up to 20 minutes (1200 seconds) to complete this task."]


def test_other_limits_stay():
    text = "Finish within the time budget.\nThe solver must return in 30 seconds per case."
    assert strip_time_limits(text) == (text, [])
