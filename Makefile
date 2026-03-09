.PHONY: test

test:
	set PYTHONPATH=src&& python -m unittest discover -s tests -v
