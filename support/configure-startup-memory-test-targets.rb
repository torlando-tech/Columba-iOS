#!/usr/bin/env ruby
# Generate the isolated DEBUG-only app/extension pair used by the startup-memory
# device suite. Production targets remain untouched; this script is loaded by
# configure-unified-hosting.rb and is safe to run repeatedly.
require 'xcodeproj'

module StartupMemoryTargetConfiguration
  include Xcodeproj::Project::Object

  APP_NAME = 'ColumbaStartupMemoryDebug'
  EXTENSION_NAME = 'ColumbaStartupMemoryDebugNetworkExtension'
  APP_BUNDLE_ID = 'network.columba.Columba.startup-memory'
  EXTENSION_BUNDLE_ID = 'network.columba.Columba.startup-memory.tunnel'
  CONDITION = 'COLUMBA_STARTUP_MEMORY_TEST'
  APP_ENTITLEMENTS = 'Sources/ColumbaApp/Resources/ColumbaStartupMemoryDebug.entitlements'
  EXTENSION_ENTITLEMENTS = 'Sources/ColumbaNetworkExtension/ColumbaStartupMemoryDebugNetworkExtension.entitlements'
  SCHEME_NAME = 'ColumbaStartupMemoryDebug'

  module_function

  def deep_copy(value)
    value.is_a?(Hash) || value.is_a?(Array) ? Marshal.load(Marshal.dump(value)) : value
  end

  def copy_simple(source, destination)
    source.simple_attributes.each do |attribute|
      attribute.set_value(destination, deep_copy(attribute.get_value(source)))
    end
  end

  def clone_phase(project, source)
    copy = project.new(source.class)
    copy_simple(source, copy)
    source.files.each do |file|
      build_file = project.new(PBXBuildFile)
      copy_simple(file, build_file)
      build_file.file_ref = file.file_ref if file.file_ref
      build_file.product_ref = file.product_ref if file.product_ref
      copy.files << build_file
    end
    copy
  end

  def clone_target(project, source, name)
    target = project.new(PBXNativeTarget)
    project.targets << target
    target.name = name
    target.product_name = name
    target.product_type = source.product_type
    target.product_install_path = source.product_install_path
    target.product_reference = project.products_group.new_product_ref_for_target(name, source.symbol_type)

    list = project.new(XCConfigurationList)
    copy_simple(source.build_configuration_list, list)
    list.default_configuration_name = 'Debug'
    source.build_configurations.each do |config|
      next unless config.name == 'Debug'
      copied = project.new(XCBuildConfiguration)
      copy_simple(config, copied)
      copied.base_configuration_reference = config.base_configuration_reference
      copied.base_configuration_reference_anchor = config.base_configuration_reference_anchor
      list.build_configurations << copied
    end
    target.build_configuration_list = list

    source.build_phases.each { |phase| target.build_phases << clone_phase(project, phase) }
    source.package_product_dependencies.each { |dependency| target.package_product_dependencies << dependency }
    target
  end

  def sync_source_phase(project, source_phase, target_phase)
    desired_refs = source_phase.files_references
    target_phase.files.to_a.each do |file|
      target_phase.remove_build_file(file) unless desired_refs.include?(file.file_ref)
    end
    source_phase.files.each do |file|
      existing = target_phase.build_file(file.file_ref)
      if existing
        copy_simple(file, existing)
        next
      end
      build_file = project.new(PBXBuildFile)
      copy_simple(file, build_file)
      build_file.file_ref = file.file_ref
      target_phase.files << build_file
    end
  end

  def configure_target(project, target, source, name, bundle_id, entitlements)
    target.name = name
    target.product_name = name
    target.product_type = source.product_type
    source_config = source.build_configurations.find { |config| config.name == 'Debug' }
    raise "missing Debug configuration on #{source.name}" unless source_config

    target.build_configurations.to_a.each do |config|
      config.remove_from_project unless config.name == 'Debug'
    end
    config = target.build_configurations.find { |item| item.name == 'Debug' }
    raise "missing Debug configuration on #{name}" unless config
    config.build_settings = deep_copy(source_config.build_settings)
    config.base_configuration_reference = source_config.base_configuration_reference
    config.base_configuration_reference_anchor = source_config.base_configuration_reference_anchor
    config.build_settings['PRODUCT_BUNDLE_IDENTIFIER'] = bundle_id
    config.build_settings['CODE_SIGN_ENTITLEMENTS'] = entitlements
    conditions = config.build_settings['SWIFT_ACTIVE_COMPILATION_CONDITIONS'].to_s.split(/\s+/)
    conditions.reject! { |condition| condition == CONDITION }
    config.build_settings['SWIFT_ACTIVE_COMPILATION_CONDITIONS'] = (conditions + [CONDITION]).join(' ')
    target.build_configuration_list.default_configuration_name = 'Debug'

    if target.source_build_phase && source.source_build_phase
      sync_source_phase(project, source.source_build_phase, target.source_build_phase)
    end
  end

  def retarget_embed(test_app, production_ne, test_ne)
    embed = test_app.copy_files_build_phases.find { |phase| phase.name == 'Embed App Extensions' }
    return unless embed
    embed.files.each do |file|
      file.file_ref = test_ne.product_reference if file.file_ref == production_ne.product_reference
    end
  end

  def retarget_extension_cleanup(test_ne)
    test_ne.shell_script_build_phases.each do |phase|
      next unless phase.name == 'Remove obsolete extension Python payload'
      phase.shell_script = phase.shell_script.gsub(
        '*/ColumbaNetworkExtension.appex', "*/#{EXTENSION_NAME}.appex"
      )
    end
  end

  def configure_scheme(project, test_app)
    scheme = Xcodeproj::XCScheme.new
    scheme.add_build_target(test_app)
    entry = scheme.build_action.entries.first
    entry.build_for_archiving = false
    entry.build_for_profiling = false
    scheme.set_launch_target(test_app)
    scheme.launch_action.build_configuration = 'Debug'
    scheme.profile_action.build_configuration = 'Debug'
    scheme.analyze_action.build_configuration = 'Debug'
    scheme.archive_action.build_configuration = 'Debug'
    scheme.test_action.build_configuration = 'Debug'
    scheme.save_as(project.path, SCHEME_NAME)
  end

  def run
    project = Xcodeproj::Project.open(File.expand_path('../Columba.xcodeproj', __dir__))
    production_app = project.targets.find { |target| target.name == 'ColumbaApp' }
    production_ne = project.targets.find { |target| target.name == 'ColumbaNetworkExtension' }
    raise 'production app or extension target is missing' unless production_app && production_ne

    test_ne = project.targets.find { |target| target.name == EXTENSION_NAME } ||
      clone_target(project, production_ne, EXTENSION_NAME)
    test_app = project.targets.find { |target| target.name == APP_NAME } ||
      clone_target(project, production_app, APP_NAME)

    configure_target(project, test_ne, production_ne, EXTENSION_NAME, EXTENSION_BUNDLE_ID, EXTENSION_ENTITLEMENTS)
    configure_target(project, test_app, production_app, APP_NAME, APP_BUNDLE_ID, APP_ENTITLEMENTS)
    test_app.add_dependency(test_ne) unless test_app.dependencies.any? { |dependency| dependency.target == test_ne }
    retarget_embed(test_app, production_ne, test_ne)
    retarget_extension_cleanup(test_ne)
    configure_scheme(project, test_app)
    project.save
  end
end

StartupMemoryTargetConfiguration.run
