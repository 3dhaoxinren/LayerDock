"""PyInstaller entry point with an absolute package import."""

if __name__ == '__main__':
    import multiprocessing
    multiprocessing.freeze_support()
    from marsdesk.webapp import main
    main()
