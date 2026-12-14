.PHONY: demo scan serve test grafico assets

demo:
	./bin/ara436 demo

scan:
	./bin/ara436 scan exemplo/workflows

serve:
	./bin/ara436 serve

test:
	PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v

grafico:
	./bin/ara436 grafico > assets/grafico.svg

assets:
	python3 tools/gerar_assets.py
